"""Bounded HTTP for a configured ONVIF device, including the Digest challenge."""

from __future__ import annotations

import asyncio
import atexit
from collections import OrderedDict
from concurrent.futures import CancelledError as FutureCancelled, TimeoutError as FutureTimeout
from pathlib import Path
import re
from threading import RLock, Thread
from urllib.parse import urlsplit, urlunsplit
from urllib.request import url2pathname
import zlib

import aiohttp
import requests
from requests.structures import CaseInsensitiveDict
from zeep.transports import Transport

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_CHUNK_BYTES = 8192
_MAX_ORIGINS_PER_DEVICE = 8
_loop_lock = RLock()
_loop = None
_loop_thread = None
_loop_closing = False
_connector = None


class CameraResponseError(requests.RequestException):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _host_key(host):
    try:
        return str(host or "").removeprefix("[").removesuffix("]").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        raise CameraResponseError("invalid_onvif_endpoint") from None


def _parse_http_address(address):
    raw = str(address or "")
    try:
        if not raw or re.search(r"[\\\x00-\x20\x7f]", raw):
            raise ValueError
        parsed = urlsplit(raw)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment or parsed.port == 0):
            raise ValueError
    except ValueError:
        raise CameraResponseError("invalid_onvif_endpoint") from None
    return parsed


def device_address(host, port, path, *, scheme="http", query=""):
    host = _host_key(host)
    if not host or re.search(r"[/@?#%\[\]\\\s]", host):
        raise CameraResponseError("invalid_onvif_endpoint")
    authority = f"[{host}]:{int(port)}" if ":" in host else f"{host}:{int(port)}"
    address = urlunsplit((scheme, authority, path, query, ""))
    _parse_http_address(address)
    return address


def on_device_endpoint(advertised, host, port, fallback_path, *, retain_query=False, allow_relative=False):
    if not advertised:
        return device_address(host, port, fallback_path)
    if allow_relative and str(advertised).startswith("/") and not str(advertised).startswith("//"):
        parsed = urlsplit(str(advertised))
        if parsed.fragment or re.search(r"[\\\x00-\x20\x7f]", str(advertised)):
            raise CameraResponseError("invalid_onvif_endpoint")
        return device_address(host, port, parsed.path or fallback_path, query=parsed.query if retain_query else "")
    parsed = _parse_http_address(advertised)
    # WSDL service advertisements are not HTTP redirects. Some devices use
    # different service ports; keep those only on the configured device host.
    same_device = _host_key(parsed.hostname) == _host_key(host)
    target_port = (parsed.port or (443 if parsed.scheme == "https" else 80)) if same_device else int(port)
    return device_address(host, target_port, parsed.path or fallback_path,
                          scheme=parsed.scheme if same_device else "http",
                          query=parsed.query if retain_query else "")


async def _close_camera_connections():
    global _connector
    # Drain cancellations before closing the shared connector. No new requests
    # are scheduled once shutdown has started.
    remaining = asyncio.all_tasks() - {asyncio.current_task()}
    for task in remaining:
        task.cancel()
    if remaining:
        await asyncio.gather(*remaining, return_exceptions=True)
    if _connector is not None:
        connector, _connector = _connector, None
        await connector.close()


def _run_camera_loop(loop):
    try:
        loop.run_forever()
    finally:
        try:
            loop.run_until_complete(_close_camera_connections())
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()


def _camera_loop():
    # Sync Zeep/worker callers share one async HTTP loop. A deadline can cancel
    # the request even while a peer is still sending headers or resolving DNS.
    global _loop, _loop_thread, _loop_closing
    with _loop_lock:
        if _loop is None or _loop.is_closed():
            _loop = asyncio.new_event_loop()
            _loop_closing = False
            _loop_thread = Thread(target=_run_camera_loop, args=(_loop,), name="onvif-http", daemon=True)
            _loop_thread.start()
        if _loop_closing:
            raise requests.ConnectionError("onvif_transport_stopping")
        return _loop


@atexit.register
def stop_camera_http_transport():
    global _loop, _loop_thread, _loop_closing
    with _loop_lock:
        if _loop is None or _loop.is_closed():
            return
        if not _loop_closing:
            _loop_closing = True
            _loop.call_soon_threadsafe(_loop.stop)
        _loop_thread.join(timeout=2)
        if not _loop_thread.is_alive():
            _loop = _loop_thread = None
            _loop_closing = False


async def _discard_auth_and_redirect_bodies(request, handler):
    response = await handler(request)
    if response.status in (401, 403) or 300 <= response.status < 400:
        # Pass only headers through Digest; never buffer an intermediate body.
        response.close()
    return response


async def _read_bounded(response, limit):
    if response.content_length is not None and response.content_length > limit:
        raise CameraResponseError("onvif_response_too_large")
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    inflater = None
    if encoding in ("gzip", "deflate"):
        inflater = zlib.decompressobj(zlib.MAX_WBITS | 16 if encoding == "gzip" else zlib.MAX_WBITS)
    elif encoding not in ("", "identity"):
        raise CameraResponseError("onvif_response_encoding_invalid")
    content = bytearray()
    received = 0
    try:
        async for block in response.content.iter_chunked(_CHUNK_BYTES):
            received += len(block)
            if received > limit:
                raise CameraResponseError("onvif_response_too_large")
            part = inflater.decompress(block, limit - len(content) + 1) if inflater is not None else block
            content.extend(part)
            if len(content) > limit:
                raise CameraResponseError("onvif_response_too_large")
        if inflater is not None and (not inflater.eof or inflater.unused_data):
            raise CameraResponseError("onvif_response_encoding_invalid")
    except zlib.error:
        raise CameraResponseError("onvif_response_encoding_invalid") from None
    return bytes(content)


class CameraHttpSession(requests.Session):
    """Small buffered Response adapter for synchronous Zeep and Media2."""

    def __init__(self, host, username, password):
        super().__init__()
        self.trust_env = False
        self._host = _host_key(host)
        self._credentials = (username or "", password or "")
        self._digest = OrderedDict()  # only mutated on the shared HTTP loop
        self._digest_loop = None

    @classmethod
    def for_address(cls, address, username, password):
        return cls(_parse_http_address(address).hostname, username, password)

    def send(self, request, **kwargs):
        # Don't expose the inherited Requests network path, which could follow
        # redirects or read bytes before our size and deadline checks.
        raise CameraResponseError("onvif_transport_required")

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, data=None, **kwargs):
        return self.request("POST", url, data=data, **kwargs)

    def request(self, method, url, *, data=None, params=None, headers=None, timeout=5,
                allow_redirects=False, stream=False, max_bytes=MAX_RESPONSE_BYTES):
        parsed = _parse_http_address(url)
        if _host_key(parsed.hostname) != self._host or allow_redirects or method.upper() not in {"GET", "POST"}:
            raise CameraResponseError("invalid_onvif_endpoint")
        # Connect to the canonical configured host, not a spelling from the
        # request that a different URL/IDNA library could normalize differently.
        url = device_address(self._host, parsed.port or (443 if parsed.scheme == "https" else 80),
                             parsed.path, scheme=parsed.scheme, query=parsed.query)
        connect, read = timeout if isinstance(timeout, tuple) else (timeout, timeout)
        total = connect + read if isinstance(timeout, tuple) else timeout
        with _loop_lock:
            loop = _camera_loop()
            future = asyncio.run_coroutine_threadsafe(
                self._request(method, url, parsed, data, params, headers, total, connect, read, max_bytes), loop)
        try:
            return future.result(timeout=total + 0.1)
        except FutureTimeout:
            future.cancel()
            raise requests.Timeout("onvif_response_timeout") from None
        except FutureCancelled:
            raise requests.ConnectionError("onvif_transport_stopping") from None

    async def _request(self, method, url, parsed, data, params, headers, total, connect, read, max_bytes):
        global _connector
        loop = asyncio.get_running_loop()
        if self._digest_loop is not loop:
            self._digest_loop = loop
            self._digest.clear()
        if _connector is None:
            _connector = aiohttp.TCPConnector(limit=64, limit_per_host=8, keepalive_timeout=10)
        origin = (parsed.scheme, self._host, parsed.port or (443 if parsed.scheme == "https" else 80))
        auth, use_lock = self._digest.pop(origin, (None, None))
        if auth is None:
            auth, use_lock = aiohttp.DigestAuthMiddleware(*self._credentials), asyncio.Lock()
        self._digest[origin] = auth, use_lock
        if len(self._digest) > _MAX_ORIGINS_PER_DEVICE:
            self._digest.popitem(last=False)
        merged = CaseInsensitiveDict(self.headers)
        merged.update(headers or {})
        # Only this client's Digest handler may put HTTP credentials on the wire.
        for name in ("Authorization", "Proxy-Authorization", "Cookie", "Host"):
            merged.pop(name, None)
        merged["Accept-Encoding"] = "identity"
        limits = aiohttp.ClientTimeout(total=total, connect=connect, sock_connect=connect, sock_read=read)
        try:
            async with asyncio.timeout(total), use_lock:
                async with aiohttp.ClientSession(
                    connector=_connector, connector_owner=False, timeout=limits, auto_decompress=False,
                    trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                    middlewares=(auth, _discard_auth_and_redirect_bodies),
                ) as client, client.request(method, url, data=data, params=params, headers=merged,
                                           allow_redirects=False) as reply:
                    if 300 <= reply.status < 400:
                        raise CameraResponseError("onvif_http_redirect_refused")
                    payload = b"" if reply.status in (401, 403) else await _read_bounded(reply, max_bytes)
                    result = requests.Response()
                    result.status_code, result.url = reply.status, url
                    result.headers = CaseInsensitiveDict(reply.headers)
                    result._content, result._content_consumed = payload, True
                    return result
        except TimeoutError:
            raise requests.Timeout("onvif_response_timeout") from None
        except aiohttp.ClientConnectionError:
            raise requests.ConnectionError("onvif_connection_failed") from None
        except (aiohttp.ClientError, UnicodeError, ValueError):
            raise CameraResponseError("onvif_invalid_http_response") from None


class CameraTransport(Transport):
    def __init__(self, *, session, wsdl_root, timeout=5, operation_timeout=5, max_bytes=MAX_RESPONSE_BYTES):
        super().__init__(session=session, timeout=timeout, operation_timeout=operation_timeout)
        self.wsdl_root = Path(wsdl_root).resolve()
        self.max_bytes = max_bytes

    def get(self, address, params, headers):
        return self.session.get(address, params=params, headers=headers, timeout=self.operation_timeout,
                                allow_redirects=False, max_bytes=self.max_bytes)

    def post(self, address, message, headers):
        return self.session.post(address, data=message, headers=headers, timeout=self.operation_timeout,
                                 allow_redirects=False, max_bytes=self.max_bytes)

    def load(self, url):
        # The adapter needs only the SDK's bundled WSDL/schema files. Loading
        # remote imports would be a second, unconstrained request path.
        value = str(url)
        path = Path(value)
        if not path.is_absolute():
            parts = urlsplit(value)
            if parts.scheme == "file" and not parts.netloc and not parts.query and not parts.fragment:
                path = Path(url2pathname(parts.path))
            elif parts.scheme or parts.netloc:
                raise CameraResponseError("onvif_external_wsdl_refused")
        path = (self.wsdl_root / path).resolve()
        if not path.is_relative_to(self.wsdl_root) or not path.is_file():
            raise CameraResponseError("onvif_external_wsdl_refused")
        with path.open("rb") as file:
            payload = file.read(MAX_RESPONSE_BYTES + 1)
        if len(payload) > MAX_RESPONSE_BYTES:
            raise CameraResponseError("onvif_response_too_large")
        return payload
