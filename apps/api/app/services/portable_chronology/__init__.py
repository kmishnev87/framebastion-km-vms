"""Build a self-contained, read-only browser viewer for one export."""
import base64
import hashlib
import json
from pathlib import Path
import re
import unicodedata


_ASSETS = Path(__file__).with_name("assets")
_PACKAGE_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
_SHA256 = re.compile(r"[a-f0-9]{64}")


def video_member(package_id: str, camera_id: int, camera_label: str, checksum: str) -> str:
    """Use a case-specific local path, never one selected by the recipient."""
    if not _PACKAGE_ID.fullmatch(package_id) or not _SHA256.fullmatch(checksum):
        raise ValueError("invalid_portable_video_identity")
    if type(camera_id) is not int or not 1 <= camera_id <= 2**31 - 1:
        raise ValueError("invalid_portable_camera_id")
    slug = re.sub(r"[^\w-]", "_", unicodedata.normalize("NFC", camera_label)).strip("_-")[:48] or "camera"
    return f"video-{package_id.replace('-', '')}/{camera_id:02d}-{slug}-{checksum[:16]}.mp4"


def viewer_html(passport: dict) -> bytes:
    """Freeze the case index in the HTML; the browser never fetches a server."""
    data = json.dumps(passport, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    data = data.translate({ord("<"): "\\u003c", ord(">"): "\\u003e", ord("&"): "\\u0026",
                           0x2028: "\\u2028", 0x2029: "\\u2029"})
    grid = (_ASSETS / "product-grid.js").read_text(encoding="utf-8")
    player = (_ASSETS / "player.js").read_text(encoding="utf-8")
    script = f"(() => {{\n{grid}\n{player}\n}})();"
    style = "\n".join((_ASSETS / name).read_text(encoding="utf-8") for name in ("product-theme.css", "player.css"))
    icon = base64.b64encode((_ASSETS / "product-chronology.png").read_bytes()).decode("ascii")
    template = (_ASSETS / "index.html").read_text(encoding="utf-8")
    script_hash = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
    if "</script" in script.lower() or "</style" in style.lower():
        raise ValueError("invalid_portable_viewer_assets")
    fields = {"CSP_HASH": script_hash, "STYLESHEET": style, "CASE_PASSPORT": data, "PLAYER_SCRIPT": script, "CHRONOLOGY_ICON": icon}
    # One substitution over the template, never over camera names or JSON.
    return re.sub(r"%%(CSP_HASH|STYLESHEET|CASE_PASSPORT|PLAYER_SCRIPT|CHRONOLOGY_ICON)%%",
                  lambda match: fields[match[1]], template).encode("utf-8")
