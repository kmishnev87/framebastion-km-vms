import base64
import hashlib
import json
from pathlib import Path
import re
import unittest

from app.services.portable_chronology import video_member, viewer_html


class PortableViewerTests(unittest.TestCase):
    def test_embedded_data_remains_data_and_template_words_are_not_expanded(self):
        passport = {"camera": "Название </script><script>%%PLAYER_SCRIPT%%</script> &  "}
        html = viewer_html(passport).decode()
        payload = re.search(r'<script id="case-passport" type="application/json">(.*?)</script>', html, re.S)[1]
        self.assertNotIn("<", payload)
        self.assertNotIn("&", payload)
        self.assertEqual(json.loads(payload), passport)
        self.assertEqual(len(re.findall(r"<script\b", html)), 2)

    def test_generated_viewer_has_no_network_dependencies_and_pins_its_script(self):
        html = viewer_html({"viewer_version": 1}).decode()
        script = re.search(r"<script>(.*?)</script>", html, re.S)[1]
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        self.assertIn(f"script-src 'sha256-{digest}'", html)
        self.assertIn("default-src 'none'", html)
        self.assertIn("img-src data:;", html)
        self.assertIn("media-src file:;", html)
        self.assertNotRegex(html, r'<(?:script|link)\b[^>]+(?:src|href)=')
        self.assertNotRegex(html, r'type="file"|webkitdirectory|createObjectURL|Выбрать папку')

    def test_viewer_embeds_product_chronology_icon_theme_and_grid(self):
        html = viewer_html({"viewer_version": 1}).decode()
        assets = Path(__file__).parents[1] / "app/services/portable_chronology/assets"
        encoded = re.search(r'<img\b[^>]+src="data:image/png;base64,([A-Za-z0-9+/=]+)"', html)[1]
        self.assertEqual(base64.b64decode(encoded), (assets / "product-chronology.png").read_bytes())
        self.assertIn((assets / "product-theme.css").read_text(encoding="utf-8"), html)
        self.assertIn((assets / "product-grid.js").read_text(encoding="utf-8"), html)
        self.assertNotRegex(html, r'<img\b[^>]+src="(?!data:image/png;base64,)')
        self.assertIn('class="chronologyCameraPanel"', html)
        self.assertIn('class="chronologyWorkspace portableWorkspace"', html)

    def test_video_path_is_safe_and_specific_to_the_export_camera_and_hash(self):
        case = "73afa2d7-567c-40ee-bb8d-81abca19011c"
        other = "53afa2d7-567c-40ee-bb8d-81abca19011c"
        member = video_member(case, 7, "../Ворота?", "a" * 64)
        self.assertEqual(member, "video-73afa2d7567c40eebb8d81abca19011c/07-Ворота-aaaaaaaaaaaaaaaa.mp4")
        self.assertNotEqual(member, video_member(other, 7, "Ворота", "a" * 64))
        self.assertNotEqual(member, video_member(case, 7, "Ворота", "b" * 64))
        with self.assertRaises(ValueError):
            video_member("file:///somewhere", 7, "Ворота", "a" * 64)

    def test_workspace_fullscreen_has_independent_panel_controls_and_product_styles(self):
        html = viewer_html({"viewer_version": 1}).decode()
        self.assertIn('id="workspace-fullscreen" data-workspace-action="fullscreen"', html)
        self.assertIn('id="workspace-sidebar-toggle" aria-controls="camera-panel"', html)
        self.assertIn('id="workspace-timeline-toggle" aria-controls="timeline-home"', html)
        self.assertIn('id="workspace-exit" hidden', html)
        self.assertIn('id="fullscreen-exit"', html)  # Separate per-camera mode.
        self.assertIn(".chronologySidebarTab,", html)
        self.assertIn(".chronologyShell.systemFullscreen .chronologyCameraPanel", html)

    def test_non_finite_offset_is_not_exported_as_json(self):
        with self.assertRaises(ValueError):
            viewer_html({"offset": float("inf")})
