import io
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from bridge import app as bridge_app
from bridge import bce


def make_test_png(
    bg_rgb: tuple[int, int, int] = (235, 228, 215),
    text_rect: tuple[int, int, int, int] | None = (40, 40, 200, 120),
    rect_rgb: tuple[int, int, int] = (40, 40, 40),
    width: int = 480,
    height: int = 800,
) -> bytes:
    img = Image.new("RGB", (width, height), bg_rgb)
    if text_rect is not None:
        draw = ImageDraw.Draw(img)
        draw.rectangle(text_rect, fill=rect_rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class FakeMouse:
    def __init__(self, page: "FakePage") -> None:
        self.page = page

    async def click(self, x: int, y: int) -> None:
        self.page.events.append(("click", x, y))
        if self.page.tap_focus_handler is not None:
            self.page.focused_input = self.page.tap_focus_handler(x, y)
        self.page.advance_frame()

    async def move(self, x: int, y: int, steps: int = 1) -> None:
        self.page.events.append(("move", x, y, steps))

    async def down(self) -> None:
        self.page.events.append(("down",))

    async def up(self) -> None:
        self.page.events.append(("up",))

    async def wheel(self, dx: float, dy: float) -> None:
        self.page.events.append(("wheel", dx, dy))


class FakeKeyboard:
    def __init__(self, page: "FakePage") -> None:
        self.page = page

    async def press(self, key: str) -> None:
        self.page.events.append(("key", key))
        if key in ("ArrowRight", "ArrowLeft"):
            self.page.advance_frame()

    async def type(self, text: str, delay: int = 0) -> None:
        self.page.events.append(("type", text, delay))


class FakePage:
    def __init__(self, frames: list[bytes]) -> None:
        self.frames = list(frames)
        self.frame_idx = 0
        self.url = "https://read.amazon.com"
        self._title = "Kindle Cloud Reader"
        self.viewport = {"width": 480, "height": 800}
        self.zoom = "1.0"
        self.closed = False
        self.history: list[str] = [self.url]
        self.history_idx = 0
        self.events: list[tuple[Any, ...]] = []
        self.focused_input: dict[str, Any] | None = None
        self.tap_focus_handler: Any = None
        self.mouse = FakeMouse(self)
        self.keyboard = FakeKeyboard(self)

    def advance_frame(self) -> None:
        self.frame_idx += 1

    def is_closed(self) -> bool:
        return self.closed

    async def title(self) -> str:
        return self._title

    async def set_viewport_size(self, viewport: dict[str, int]) -> None:
        self.viewport = dict(viewport)
        self.events.append(("viewport", viewport["width"], viewport["height"]))

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> None:
        self.url = url
        self._title = f"Title: {url}"
        self.history = self.history[: self.history_idx + 1] + [url]
        self.history_idx = len(self.history) - 1
        self.focused_input = None
        self.events.append(("goto", url))

    async def reload(self, wait_until: str = "domcontentloaded", timeout: int = 20000) -> None:
        self.focused_input = None
        self.events.append(("reload", self.url))

    async def go_back(self, wait_until: str = "domcontentloaded", timeout: int = 15000) -> Any:
        self.events.append(("back",))
        if self.history_idx > 0:
            self.history_idx -= 1
            self.url = self.history[self.history_idx]
            self._title = f"Title: {self.url}"
            self.focused_input = None
            return {"ok": True}
        return None

    async def go_forward(self, wait_until: str = "domcontentloaded", timeout: int = 15000) -> Any:
        self.events.append(("forward",))
        if self.history_idx + 1 < len(self.history):
            self.history_idx += 1
            self.url = self.history[self.history_idx]
            self._title = f"Title: {self.url}"
            self.focused_input = None
            return {"ok": True}
        return None

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if "dispatchEvent(new Event('resize'))" in script:
            self.zoom = ""
            self.events.append(("resize_reflow",))
            return None
        if "activeElement" in script:
            if self.focused_input is None:
                return {"focused": False, "inputType": "text", "placeholder": ""}
            return dict(self.focused_input)
        if "library-item-option-" in script:
            return getattr(self, "scrape_payload", {"site": "kindle", "url": self.url, "books": []})
        return None

    async def screenshot(
        self,
        type: str = "png",
        quality: int | None = None,
        timeout: int = 10000,
        clip: dict | None = None,
    ) -> bytes:
        self.last_clip = clip
        idx = min(self.frame_idx, len(self.frames) - 1)
        png_bytes = self.frames[idx]
        if type == "jpeg":
            return bridge_app.png_to_jpeg(png_bytes, quality=quality or 75)
        return png_bytes


class FakeCdpSession:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(params or {})
        self.calls.append((method, payload))
        self.page.events.append(("cdp", method, payload))
        return {}


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.pages = [page]
        self.cdp_session = FakeCdpSession(page)

    async def new_cdp_session(self, page: FakePage) -> FakeCdpSession:
        return self.cdp_session

    async def close(self) -> None:
        pass


class FakeBrowserManager(bridge_app.BrowserManager):
    def __init__(self, frames: list[bytes], profile_dir: Path) -> None:
        super().__init__(profile_dir)
        self.fake_page = FakePage(frames)
        self.fake_context = FakeContext(self.fake_page)

    async def ensure_ready(self, force_restart: bool = False) -> bool:
        self._context = self.fake_context
        self._page = self.fake_page
        self.ready = True
        self.current_url = self.fake_page.url
        self.page_title = await self.fake_page.title()
        return True

    async def close(self) -> None:
        self.ready = False


@pytest.fixture()
def test_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    frames = [
        make_test_png(bg_rgb=(236, 229, 214), text_rect=(40, 40, 220, 120)),
        make_test_png(bg_rgb=(236, 229, 214), text_rect=(100, 200, 340, 320)),
        make_test_png(bg_rgb=(236, 229, 214), text_rect=(100, 200, 340, 320)),
    ]
    cache_dir = tmp_path / "cache"
    fake_browser = FakeBrowserManager(frames, tmp_path / "profile")
    cap_mgr = bridge_app.CaptureManager(fake_browser, cache_dir)
    cat_mgr = bridge_app.CatalogManager(fake_browser, cap_mgr, cache_dir)

    monkeypatch.setattr(bridge_app, "browser_manager", fake_browser)
    monkeypatch.setattr(bridge_app, "capture_manager", cap_mgr)
    monkeypatch.setattr(bridge_app, "catalog_manager", cat_mgr)
    monkeypatch.setattr(bridge_app, "CATALOG_PREPARE_SETTLE_S", 0.0)
    monkeypatch.setattr(bridge_app, "REMOTE_READER_TOKEN", "")

    with TestClient(bridge_app.app) as client:
        yield client, fake_browser, cap_mgr


def test_white_clip_1bit_conversion_zero_speckles():
    sepia_blank = make_test_png(bg_rgb=(235, 228, 215), text_rect=None)
    raw_text, _, w, h = bridge_app.encode_1bit_raw(sepia_blank, render_mode="text")
    assert (w, h) == (480, 800)
    assert len(raw_text) == 48000
    assert raw_text == b"\xff" * 48000

    raw_dither, _, _, _ = bridge_app.encode_1bit_raw(sepia_blank, render_mode="dither")
    assert len(raw_dither) == 48000
    assert raw_dither == b"\xff" * 48000

    dark_page = make_test_png(bg_rgb=(70, 70, 70), text_rect=None)
    raw_dark, _, _, _ = bridge_app.encode_1bit_raw(dark_page, render_mode="text")
    assert raw_dark == b"\x00" * 48000

    mid_page = make_test_png(bg_rgb=(160, 160, 160), text_rect=None)
    raw_mid_text, _, _, _ = bridge_app.encode_1bit_raw(mid_page, render_mode="text")
    raw_mid_dither, _, _, _ = bridge_app.encode_1bit_raw(mid_page, render_mode="dither")
    assert raw_mid_text == b"\xff" * 48000
    assert raw_mid_dither != b"\xff" * 48000 and raw_mid_dither != b"\x00" * 48000


def test_health_status_sites_and_backward_compat_apps(test_client):
    client, _, _ = test_client
    health = client.get("/health")
    assert health.status_code == 200
    hdata = health.json()
    assert hdata["ok"] is True
    assert hdata["service"] == "carrelcast"
    assert hdata["backend"] == "chromium"
    assert hdata["adbConnected"] is True
    assert hdata["browserReady"] is True
    assert hdata["currentUrl"] == "https://read.amazon.com"
    assert hdata["pageTitle"] == "Kindle Cloud Reader"

    resp = client.get("/api/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["backend"] == "chromium"
    assert data["adbConnected"] is True
    assert data["browserReady"] is True
    assert [s["id"] for s in data["sites"]] == ["kindle", "libby", "gutenberg", "archive"]
    assert len(data["apps"]) == len(data["sites"])
    by_id = {a["id"]: a for a in data["apps"]}
    assert by_id["kindle"]["package"] == "https://read.amazon.com"
    assert by_id["kindle"]["url"] == "https://read.amazon.com"
    assert by_id["kindle"]["installed"] is True
    assert by_id["kindle"]["turnMethod"] == "arrow_right"
    assert by_id["gutenberg"]["turnMethod"] == "tap_right"


def test_navigation_and_input_controls(test_client):
    client, fake_browser, _ = test_client
    page = fake_browser.fake_page

    # Launch by site ID
    r = client.post("/api/input", json={"type": "launch", "package": "libby"})
    assert r.status_code == 200
    assert r.json()["currentUrl"] == "https://libbyapp.com"

    # Launch by legacy Android package name alias
    r = client.post("/api/input", json={"type": "launch", "package": "com.amazon.kindle"})
    assert r.status_code == 200
    assert r.json()["currentUrl"] == "https://read.amazon.com"

    # Launch by direct URL and navigate
    r = client.post("/api/input", json={"type": "navigate", "url": "https://www.gutenberg.org"})
    assert r.status_code == 200
    assert r.json()["currentUrl"] == "https://www.gutenberg.org"

    # Reject non-http schemes
    assert client.post("/api/input", json={"type": "navigate", "url": "file:///etc/passwd"}).status_code == 400
    assert client.post("/api/input", json={"type": "launch", "package": "javascript:alert(1)"}).status_code == 400

    # Back / Forward / Reload
    assert client.post("/api/input", json={"type": "back"}).json()["currentUrl"] == "https://read.amazon.com"
    assert client.post("/api/input", json={"type": "forward"}).json()["currentUrl"] == "https://www.gutenberg.org"
    assert client.post("/api/input", json={"type": "reload"}).status_code == 200

    # Android keycode mappings + string key names
    assert client.post("/api/input", json={"type": "key", "keycode": 25}).status_code == 200
    assert client.post("/api/input", json={"type": "key", "keycode": 24}).status_code == 200
    assert client.post("/api/input", json={"type": "key", "keycode": 66}).status_code == 200
    assert client.post("/api/input", json={"type": "key", "keycode": 67}).status_code == 200
    assert client.post("/api/input", json={"type": "key", "keycode": 4}).status_code == 200
    assert client.post("/api/input", json={"type": "key", "keycode": 3}).status_code == 200
    assert client.post("/api/input", json={"type": "key", "key": "PageDown"}).status_code == 200

    assert ("key", "ArrowRight") in page.events
    assert ("key", "ArrowLeft") in page.events
    assert ("key", "Enter") in page.events
    assert ("key", "Backspace") in page.events
    assert ("key", "PageDown") in page.events

    # Text input with special characters
    assert client.post("/api/input", json={"type": "text", "text": "user@example.com!"}).status_code == 200
    assert ("type", "user@example.com!", 10) in page.events

    # Vertical swipe -> mouse wheel scroll
    page.events.clear()
    assert (
        client.post(
            "/api/input",
            json={"type": "swipe", "x1": 240, "y1": 600, "x2": 240, "y2": 200, "durationMs": 200},
        ).status_code
        == 200
    )
    wheels = [e for e in page.events if e[0] == "wheel"]
    assert wheels and sum(e[2] for e in wheels) == pytest.approx(400.0)

    # Horizontal swipe -> ArrowRight page turn
    page.events.clear()
    assert (
        client.post(
            "/api/input",
            json={"type": "swipe", "x1": 400, "y1": 400, "x2": 100, "y2": 405, "durationMs": 200},
        ).status_code
        == 200
    )
    assert ("key", "ArrowRight") in page.events


def test_display_text_size_and_profile_resize(test_client):
    client, fake_browser, _ = test_client
    page = fake_browser.fake_page
    cdp = fake_browser.fake_context.cdp_session

    r = client.post("/api/display/text-size", json={"action": "larger"})
    assert r.status_code == 200
    assert r.json()["display"]["fontScale"] == 1.15
    assert page.zoom == ""
    expected_w = round(480 / 1.15)
    expected_h = round(800 / (480 / expected_w))
    assert page.viewport == {"width": expected_w, "height": expected_h}
    method, params = cdp.calls[-1]
    assert method == "Emulation.setDeviceMetricsOverride"
    assert params["width"] == expected_w
    assert params["height"] == expected_h
    assert params["deviceScaleFactor"] == pytest.approx(480 / expected_w, rel=1e-4)

    # On Kindle (read.amazon.com), CSS width stays >= MIN_KINDLE_PAGINATED_CSS_WIDTH (372)
    # so Kindle Cloud Reader remains in discrete paginated mode instead of vertical scroll.
    r = client.post("/api/display/text-size", json={"fontScale": 1.5, "dpi": 219})
    assert r.status_code == 200
    assert r.json()["display"]["fontScale"] == 1.5
    assert page.viewport == {"width": 372, "height": 620}
    _, params = cdp.calls[-1]
    assert params["width"] == 372
    assert params["height"] == 620
    assert params["deviceScaleFactor"] == pytest.approx(480 / 372, rel=1e-4)

    # Tap at physical center (240, 400) scales to Kindle CSS viewport center (186, 310)
    page.events.clear()
    tap_resp = client.post("/api/input", json={"type": "tap", "x": 240, "y": 400})
    assert tap_resp.status_code == 200
    clicks = [e for e in page.events if e[0] == "click"]
    assert clicks == [("click", 186, 310)]

    # On non-Kindle sites (e.g. Libby), viewport scales freely down to 320x533 at 1.5x.
    assert client.post("/api/input", json={"type": "launch", "package": "libby"}).status_code == 200
    assert page.viewport == {"width": 320, "height": 533}
    _, params = cdp.calls[-1]
    assert params["width"] == 320
    assert params["height"] == 533
    assert params["deviceScaleFactor"] == pytest.approx(1.5, rel=1e-4)

    # Off-by-1px raw screenshot is normalized back to exact target reader pixels
    off_by_one = make_test_png(width=479, height=799)
    normalized = bridge_app.normalize_frame_size(off_by_one, 480, 800, fmt="PNG")
    with Image.open(io.BytesIO(normalized)) as im:
        assert im.size == (480, 800)

    r = client.post("/api/display/text-size", json={"action": "reset"})
    assert r.status_code == 200
    assert r.json()["display"]["fontScale"] == 1.0
    assert r.json()["display"]["dpi"] == 219
    assert page.viewport == {"width": 480, "height": 800}
    _, params = cdp.calls[-1]
    assert params["deviceScaleFactor"] == 1.0

    r = client.post("/api/display/profile", json={"width": 600, "height": 800, "dpi": 219})
    assert r.status_code == 200
    assert r.json()["display"]["width"] == 600
    assert page.viewport == {"width": 600, "height": 800}

    # On an open Kindle book (?asin=...), viewport overscans past Kindle's desktop gutters
    # and passes an exact clip rect to page.screenshot() while mapping taps inside the clip.
    assert client.post("/api/display/profile", json={"width": 480, "height": 800, "dpi": 219}).status_code == 200
    assert client.post("/api/display/text-size", json={"fontScale": 1.25}).status_code == 200
    assert client.post("/api/input", json={"type": "navigate", "url": "https://read.amazon.com/?asin=B0GR711WBV"}).status_code == 200
    assert page.viewport == {"width": 500, "height": 776}
    assert client.get("/api/frame.png").status_code == 200
    assert page.last_clip == {"x": 58, "y": 54, "width": 384, "height": 640}
    page.events.clear()
    assert client.post("/api/input", json={"type": "tap", "x": 240, "y": 400}).status_code == 200
    assert [e for e in page.events if e[0] == "click"] == [("click", 250, 374)]


def test_frame_preview1bit_modes_and_ws_stream(test_client):
    client, fake_browser, _ = test_client
    for mode in ("text", "dither"):
        r = client.get(f"/api/frame.png?preview1bit=1&renderMode={mode}")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/png"
        with Image.open(io.BytesIO(r.content)) as im:
            assert im.mode == "1"
            assert im.size == (480, 800)

    with client.websocket_connect("/api/stream?format=jpeg&quality=75&fps=5&preview1bit=0") as ws:
        frame_bytes = ws.receive_bytes()
        assert frame_bytes[:2] == b"\xff\xd8"  # JPEG SOI
        ws.send_text(json.dumps({"type": "launch", "package": "libby"}))
        # Confirm command processed cleanly, input_focus event sent, and frames keep streaming
        saw_focus_event = False
        frame_bytes_2 = b""
        for _ in range(10):
            msg = ws.receive()
            if msg.get("text"):
                evt = json.loads(msg["text"])
                if evt.get("type") == "input_focus":
                    assert evt["focused"] is False
                    saw_focus_event = True
            elif msg.get("bytes"):
                frame_bytes_2 = msg["bytes"]
            if saw_focus_event and len(frame_bytes_2) > 100:
                break
        assert saw_focus_event is True
        assert len(frame_bytes_2) > 100
    assert fake_browser.fake_page.url == "https://libbyapp.com"


def test_encrypted_capture_zero_plaintext_and_book_bce_roundtrip(test_client):
    client, fake_browser, cap_mgr = test_client
    priv, pub = bce.generate_p256_keypair()

    expected_page0, _, _, _ = bridge_app.encode_1bit_raw(
        fake_browser.fake_page.frames[0], render_mode="text"
    )
    expected_page1, _, _, _ = bridge_app.encode_1bit_raw(
        fake_browser.fake_page.frames[1], render_mode="text"
    )

    r = client.post(
        "/api/capture/start",
        json={
            "title": "Encrypted Sample",
            "author": "Jane Doe",
            "paceMs": 400,
            "maxPages": 0,  # Let duplicate-frame detection stop cleanly at end of book!
            "turnMethod": "arrow_right",
            "renderMode": "text",
            "recipientPubKey": pub.hex(),
        },
    )
    assert r.status_code == 200
    summary = r.json()
    job_id = summary["jobId"]
    assert summary["encrypted"] is True
    assert summary["bceReady"] is True
    assert summary["author"] == "Jane Doe"
    assert summary["renderMode"] == "text"

    deadline = time.monotonic() + 8.0
    manifest = {}
    while time.monotonic() < deadline:
        manifest = client.get(f"/api/capture/{job_id}/manifest").json()
        if manifest["status"] == "completed":
            break
        time.sleep(0.05)

    assert manifest["status"] == "completed"
    assert manifest["complete"] is True
    assert manifest["pagesCaptured"] == 2
    assert manifest["encrypted"] is True
    assert manifest["bceReady"] is True

    manifest_text = (cap_mgr.cache_dir / job_id / "manifest.json").read_text()
    assert "bookKey" not in manifest_text
    assert "sha256" not in manifest["pages"][0]

    job_dir = cap_mgr.cache_dir / job_id
    all_files = [p.relative_to(job_dir).as_posix() for p in job_dir.rglob("*") if p.is_file()]
    assert not any(f.endswith(".png") or f.endswith(".z1b") for f in all_files)
    assert "pages/page_000000.bcechunk" in all_files
    assert "pages/page_000001.bcechunk" in all_files

    assert client.get(f"/api/capture/{job_id}/pages/0").status_code == 409
    assert job_id not in cap_mgr._bce_sessions

    r_bce = client.get(f"/api/capture/{job_id}/book.bce")
    assert r_bce.status_code == 200
    assert r_bce.headers["content-type"] == "application/octet-stream"
    assert int(r_bce.headers["content-length"]) == len(r_bce.content)

    decrypted = bce.decrypt_bce(r_bce.content, priv)
    assert decrypted.header.payload_type == bce.PAYLOAD_PAGEBOOK
    assert decrypted.header.flags == (bce.FLAG_ZLIB | bce.FLAG_COMPLETE)
    assert decrypted.header.title == "Encrypted Sample"
    assert decrypted.header.author == "Jane Doe"
    assert decrypted.header.width == 480
    assert decrypted.header.height == 800
    assert len(decrypted.chunks) == 2
    assert decrypted.chunks[0] == expected_page0
    assert decrypted.chunks[1] == expected_page1
    assert len(decrypted.chunks[0]) == 48000

    assert client.delete(f"/api/capture/{job_id}").status_code == 200
    assert not job_dir.exists()


def test_legacy_unencrypted_capture_still_works(test_client):
    client, _, _ = test_client
    r = client.post(
        "/api/capture/start",
        json={"title": "Legacy Book", "maxPages": 1, "renderMode": "text"},
    )
    assert r.status_code == 200
    job = r.json()
    assert job["encrypted"] is False
    assert job["bceReady"] is False

    r_raw = client.get(f"/api/capture/{job['jobId']}/pages/0?format=1bit_raw")
    assert r_raw.status_code == 200
    assert len(r_raw.content) == 48000

    r_bce = client.get(f"/api/capture/{job['jobId']}/book.bce")
    assert r_bce.status_code == 400


def test_encrypt_epub_endpoint(test_client):
    client, _, _ = test_client
    priv, pub = bce.generate_p256_keypair()
    fake_epub = b"PK\x03\x04" + (b"Chapter 1: Call me Ishmael.\n" * 3000)

    r = client.post(
        "/api/bce/encrypt-epub",
        data={
            "recipientPubKey": pub.hex(),
            "title": "Moby-Dick",
            "author": "Herman Melville",
        },
        files={"file": ("moby.epub", fake_epub, "application/epub+zip")},
    )
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["x-bce-payload-type"] == "epub"

    decrypted = bce.decrypt_bce(r.content, priv)
    assert decrypted.header.payload_type == bce.PAYLOAD_EPUB
    assert decrypted.header.title == "Moby-Dick"
    assert decrypted.header.author == "Herman Melville"
    assert decrypted.header.original_size == len(fake_epub)
    assert decrypted.epub_bytes == fake_epub

    r_bad = client.post(
        "/api/bce/encrypt-epub",
        data={"recipientPubKey": "deadbeef", "title": "Bad"},
        files={"file": ("bad.epub", b"PK\x03\x04test", "application/epub+zip")},
    )
    assert r_bad.status_code == 400


def test_custom_sites_json_parsing():
    custom = json.dumps(
        [
            {"id": "docs", "label": "My Docs", "url": "https://example.org/read", "turnMethod": "tap_right"},
            {"id": "bad", "label": "Bad", "url": "file:///etc/passwd"},
        ]
    )
    # Invalid item fails validation and falls back safely
    fallback = bridge_app.load_sites_config(custom)
    assert [s["id"] for s in fallback] == ["kindle", "libby", "gutenberg", "archive"]

    valid_json = json.dumps(
        [{"id": "custom", "label": "Custom Reader", "url": "https://example.org/read", "turnMethod": "tap_right"}]
    )
    parsed = bridge_app.load_sites_config(valid_json)
    assert parsed == [
        {"id": "custom", "label": "Custom Reader", "url": "https://example.org/read", "turnMethod": "tap_right"}
    ]


def test_catalog_sync_merge_and_prepare_workflow(test_client):
    client, fake_browser, cap_mgr = test_client
    page = fake_browser.fake_page
    priv, pub = bce.generate_p256_keypair()

    # Initially empty catalog
    r0 = client.get("/api/catalog")
    assert r0.status_code == 200
    assert r0.json()["books"] == []
    assert r0.json()["lastSyncedAt"] is None
    assert r0.json()["currentSite"] == "kindle"

    # Sync Kindle library DOM items
    page.scrape_payload = {
        "site": "kindle",
        "url": "https://read.amazon.com/kindle-library",
        "books": [
            {
                "id": "kindle:B08XYZ1234",
                "site": "kindle",
                "title": "Dune",
                "author": "Frank Herbert",
                "coverUrl": "https://m.media-amazon.com/images/I/dune.jpg",
                "openUrl": "https://read.amazon.com/?asin=B08XYZ1234",
            },
            {
                "id": "kindle:B09ABC5678",
                "site": "kindle",
                "title": "Hyperion",
                "author": "Dan Simmons",
                "coverUrl": None,
                "openUrl": "https://read.amazon.com/?asin=B09ABC5678",
            },
        ],
    }
    r_sync = client.post("/api/catalog/sync")
    assert r_sync.status_code == 200
    sync_data = r_sync.json()
    assert sync_data["lastSyncedAt"] is not None
    assert len(sync_data["books"]) == 2
    by_id = {b["id"]: b for b in sync_data["books"]}
    assert by_id["kindle:B08XYZ1234"]["status"] == "available"
    assert by_id["kindle:B08XYZ1234"]["openUrl"] == "https://read.amazon.com/?asin=B08XYZ1234"
    assert (cap_mgr.cache_dir / "catalog.json").is_file()

    # Syncing when currently inside a single book (empty scrape) MUST NOT wipe prior catalog!
    page.scrape_payload = {"site": "kindle", "url": "https://read.amazon.com/?asin=B08XYZ1234", "books": []}
    r_sync_empty = client.post("/api/catalog/sync")
    assert r_sync_empty.status_code == 200
    assert len(r_sync_empty.json()["books"]) == 2

    # Syncing Libby merges into existing catalog without wiping Kindle books
    page.url = "https://libbyapp.com/shelf"
    page.scrape_payload = {
        "site": "libby",
        "url": "https://libbyapp.com/shelf",
        "books": [
            {
                "id": "",
                "site": "libby",
                "title": "Piranesi",
                "author": "Susanna Clarke",
                "coverUrl": "https://img.overdrive.com/piranesi.jpg",
                "openUrl": "https://libbyapp.com/open/loan/123",
            }
        ],
    }
    r_libby = client.post("/api/catalog/sync")
    assert r_libby.status_code == 200
    assert r_libby.json()["currentSite"] == "libby"
    assert len(r_libby.json()["books"]) == 3

    # Unknown book returns 404
    assert client.post("/api/catalog/kindle:DOESNOTEXIST/prepare", json={}).status_code == 404

    # Prepare Dune with BCE1 encryption & custom viewport
    page.frame_idx = 0
    r_prep = client.post(
        "/api/catalog/kindle:B08XYZ1234/prepare",
        json={
            "recipientPubKey": pub.hex(),
            "paceMs": 400,
            "maxPages": 1,
            "renderMode": "text",
            "width": 480,
            "height": 800,
        },
    )
    assert r_prep.status_code == 200
    job = r_prep.json()
    assert job["complete"] is True
    assert job["encrypted"] is True
    assert job["catalogBookId"] == "kindle:B08XYZ1234"
    assert page.url == "https://read.amazon.com/?asin=B08XYZ1234"

    # Calling prepare again with matching params returns the existing completed job immediately!
    r_prep_again = client.post(
        "/api/catalog/kindle:B08XYZ1234/prepare",
        json={
            "recipientPubKey": pub.hex(),
            "maxPages": 1,
            "width": 480,
            "height": 800,
        },
    )
    assert r_prep_again.status_code == 200
    assert r_prep_again.json()["jobId"] == job["jobId"]

    # GET /api/catalog now reflects Dune as ready with jobId + encrypted=True
    cat = client.get("/api/catalog").json()
    dune = next(b for b in cat["books"] if b["id"] == "kindle:B08XYZ1234")
    assert dune["status"] == "ready"
    assert dune["jobId"] == job["jobId"]
    assert dune["pagesCaptured"] == 1
    assert dune["complete"] is True
    assert dune["encrypted"] is True

    # Download and decrypt the prepared book.bce
    r_bce = client.get(f"/api/capture/{job['jobId']}/book.bce")
    assert r_bce.status_code == 200
    dec = bce.decrypt_bce(r_bce.content, priv)
    assert dec.header.title == "Dune"
    assert dec.header.author == "Frank Herbert"
    assert len(dec.chunks[0]) == 48000

    # Also confirm a standalone manual capture job appears merged in GET /api/catalog
    r_manual = client.post(
        "/api/capture/start",
        json={"title": "Manual Capture", "maxPages": 1, "renderMode": "text"},
    )
    assert r_manual.status_code == 200
    manual_job_id = r_manual.json()["jobId"]
    cat2 = client.get("/api/catalog").json()
    manual_entry = next(b for b in cat2["books"] if b["jobId"] == manual_job_id)
    assert manual_entry["title"] == "Manual Capture"
    assert manual_entry["status"] == "ready"
    assert manual_entry["complete"] is True


def _receive_next_input_focus(ws: Any, max_messages: int = 12) -> dict[str, Any]:
    for _ in range(max_messages):
        msg = ws.receive()
        if msg.get("text"):
            parsed = json.loads(msg["text"])
            if parsed.get("type") == "input_focus":
                return parsed
    raise AssertionError("Did not receive input_focus JSON frame over WebSocket")


def test_input_focus_detection_ws_and_rest(test_client):
    client, fake_browser, _ = test_client
    page = fake_browser.fake_page

    def handle_tap(x: int, y: int) -> dict[str, Any] | None:
        if y == 100:
            return {"focused": True, "inputType": "email", "placeholder": "Email address"}
        if y == 200:
            return {"focused": True, "inputType": "password", "placeholder": "Password"}
        if y == 300:
            # Non-text <input type="button"> must always normalize to focused: False
            return {"focused": True, "inputType": "button", "placeholder": "Continue"}
        return {"focused": False, "inputType": "text", "placeholder": ""}

    page.tap_focus_handler = handle_tap

    # 1. Verify POST /api/input returns inputFocus on tap (email, password, button -> unfocused)
    r_email = client.post("/api/input", json={"type": "tap", "x": 200, "y": 100})
    assert r_email.status_code == 200
    assert r_email.json()["inputFocus"] == {
        "type": "input_focus",
        "focused": True,
        "inputType": "email",
        "placeholder": "Email address",
    }

    r_pass = client.post("/api/input", json={"type": "tap", "x": 200, "y": 200})
    assert r_pass.status_code == 200
    assert r_pass.json()["inputFocus"] == {
        "type": "input_focus",
        "focused": True,
        "inputType": "password",
        "placeholder": "Password",
    }

    r_btn = client.post("/api/input", json={"type": "tap", "x": 200, "y": 300})
    assert r_btn.status_code == 200
    assert r_btn.json()["inputFocus"] == {
        "type": "input_focus",
        "focused": False,
        "inputType": "text",
        "placeholder": "",
    }

    # Verify all non-text input types normalize to focused: False
    for non_text in (
        "button",
        "submit",
        "reset",
        "checkbox",
        "radio",
        "hidden",
        "range",
        "file",
        "image",
        "color",
    ):
        norm = bridge_app.BrowserManager._normalize_focused_input_info(
            {"focused": True, "inputType": non_text, "placeholder": "Ignored"}
        )
        assert norm == {
            "type": "input_focus",
            "focused": False,
            "inputType": "text",
            "placeholder": "",
        }

    # Non-tap POST /api/input stays backward-compatible without inputFocus
    r_key = client.post("/api/input", json={"type": "key", "key": "Enter"})
    assert r_key.status_code == 200
    assert "inputFocus" not in r_key.json()

    # 2. Verify WS /api/stream initial input_focus when field is already focused on connect,
    #    plus input_focus frames right after tap, key, navigate, and launch.
    page.focused_input = {"focused": True, "inputType": "email", "placeholder": "Amazon email"}
    with client.websocket_connect("/api/stream?format=jpeg&quality=75&fps=2&preview1bit=0") as ws:
        initial_evt = _receive_next_input_focus(ws)
        assert initial_evt == {
            "type": "input_focus",
            "focused": True,
            "inputType": "email",
            "placeholder": "Amazon email",
        }

        # Tap password box
        ws.send_text(json.dumps({"type": "tap", "x": 200, "y": 200}))
        evt_pass = _receive_next_input_focus(ws)
        assert evt_pass == {
            "type": "input_focus",
            "focused": True,
            "inputType": "password",
            "placeholder": "Password",
        }

        # Tap non-text button -> focused: False
        ws.send_text(json.dumps({"type": "tap", "x": 200, "y": 300}))
        evt_btn = _receive_next_input_focus(ws)
        assert evt_btn == {
            "type": "input_focus",
            "focused": False,
            "inputType": "text",
            "placeholder": "",
        }

        # Tap email again, then press key and navigate -> focus updates sent each time
        ws.send_text(json.dumps({"type": "tap", "x": 200, "y": 100}))
        evt_email = _receive_next_input_focus(ws)
        assert evt_email["focused"] is True
        assert evt_email["inputType"] == "email"

        ws.send_text(json.dumps({"type": "key", "key": "Enter"}))
        evt_key = _receive_next_input_focus(ws)
        assert evt_key["type"] == "input_focus"
        assert evt_key["focused"] is True

        ws.send_text(json.dumps({"type": "navigate", "url": "https://www.gutenberg.org"}))
        evt_nav = _receive_next_input_focus(ws)
        assert evt_nav == {
            "type": "input_focus",
            "focused": False,
            "inputType": "text",
            "placeholder": "",
        }


