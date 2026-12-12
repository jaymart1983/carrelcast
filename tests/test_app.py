import io
import time
from pathlib import Path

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


class FakeAdbManager(bridge_app.AdbManager):
    def __init__(self, frames: list[bytes]) -> None:
        super().__init__("fake-redroid:5555")
        self.frames = list(frames)
        self.frame_idx = 0
        self.commands: list[str] = []
        self.inputs: list[dict] = []
        self.connected = True
        self.keyguard_unlocked = False

    async def _run_adb(self, *args: str, timeout: float = 10.0) -> tuple[int, bytes, bytes]:
        self.commands.append(" ".join(args))
        if args[:1] == ("devices",):
            return 0, b"List of devices attached\nfake-redroid:5555\tdevice\n", b""
        if args[:1] == ("connect",):
            return 0, b"connected to fake-redroid:5555\n", b""
        if "shell" in args:
            cmd = args[-1]
            if "wm size" in cmd:
                return (
                    0,
                    b"Physical size: 480x800\n__SEP__\nPhysical density: 219\n__SEP__\n1.0\n",
                    b"",
                )
            if "pm list packages" in cmd:
                out = (
                    "package:android\n"
                    "package:com.aurora.store\n"
                    "package:com.amazon.kindle\n"
                    "package:org.readera\n"
                    "__THIRD__\n"
                    "package:com.aurora.store\n"
                    "package:com.amazon.kindle\n"
                    "package:org.readera\n"
                ).encode()
                return 0, out, b""
            return 0, b"ok\n", b""
        return 0, b"", b""

    async def screencap_png(self, timeout: float = 10.0) -> bytes:
        idx = min(self.frame_idx, len(self.frames) - 1)
        return self.frames[idx]

    async def send_input(self, payload: dict) -> None:
        self.inputs.append(payload)
        if payload.get("type") in ("tap", "key"):
            self.frame_idx += 1


@pytest.fixture()
def test_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    frames = [
        make_test_png(bg_rgb=(236, 229, 214), text_rect=(40, 40, 220, 120)),
        make_test_png(bg_rgb=(236, 229, 214), text_rect=(100, 200, 340, 320)),
        make_test_png(bg_rgb=(236, 229, 214), text_rect=(100, 200, 340, 320)),
    ]
    fake_adb = FakeAdbManager(frames)
    fake_adb.connected = False
    cap_mgr = bridge_app.CaptureManager(fake_adb, tmp_path / "cache")

    monkeypatch.setattr(bridge_app, "adb_manager", fake_adb)
    monkeypatch.setattr(bridge_app, "capture_manager", cap_mgr)
    monkeypatch.setattr(bridge_app, "REMOTE_READER_TOKEN", "")

    with TestClient(bridge_app.app) as client:
        yield client, fake_adb, cap_mgr


def test_white_clip_1bit_conversion_zero_speckles():
    # Off-white / sepia paper background (luminance ~228 >= 215) must be 100% pure white (0xFF).
    sepia_blank = make_test_png(bg_rgb=(235, 228, 215), text_rect=None)
    raw_text, _, w, h = bridge_app.encode_1bit_raw(sepia_blank, render_mode="text")
    assert (w, h) == (480, 800)
    assert len(raw_text) == 48000
    assert raw_text == b"\xff" * 48000

    raw_dither, _, _, _ = bridge_app.encode_1bit_raw(sepia_blank, render_mode="dither")
    assert len(raw_dither) == 48000
    assert raw_dither == b"\xff" * 48000

    # Dark text (luminance 70 <= 90) must map to solid black (0x00).
    dark_page = make_test_png(bg_rgb=(70, 70, 70), text_rect=None)
    raw_dark, _, _, _ = bridge_app.encode_1bit_raw(dark_page, render_mode="text")
    assert raw_dark == b"\x00" * 48000

    # Midtone gray (160) is crisp uniform white in text mode (>=153), but dithered in dither mode.
    mid_page = make_test_png(bg_rgb=(160, 160, 160), text_rect=None)
    raw_mid_text, _, _, _ = bridge_app.encode_1bit_raw(mid_page, render_mode="text")
    raw_mid_dither, _, _, _ = bridge_app.encode_1bit_raw(mid_page, render_mode="dither")
    assert raw_mid_text == b"\xff" * 48000
    assert raw_mid_dither != b"\xff" * 48000 and raw_mid_dither != b"\x00" * 48000


def test_status_auto_unlock_and_dynamic_apps(test_client):
    client, fake_adb, _ = test_client
    resp = client.get("/api/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["service"] == "carrelcast"
    assert data["adbConnected"] is True
    assert data["keyguardUnlocked"] is True

    # Confirm all 4 auto-unlock commands were sent via ADB.
    unlock_cmds = [c for c in fake_adb.commands if "locksettings set-disabled true" in c]
    assert unlock_cmds, "Expected auto-unlock keyguard command on connect"
    assert "wm dismiss-keyguard" in unlock_cmds[0]
    assert "svc power stayon true" in unlock_cmds[0]
    assert "settings put system screen_off_timeout 2147483647" in unlock_cmds[0]

    # Confirm core apps + dynamic third-party app (ReadEra) are reported.
    by_pkg = {a["package"]: a for a in data["apps"]}
    assert by_pkg["com.amazon.kindle"]["installed"] is True
    assert by_pkg["com.kobobooks.android"]["installed"] is False
    assert by_pkg["com.overdrive.mobile.android.libby"]["installed"] is False
    assert by_pkg["com.aurora.store"]["installed"] is True
    assert by_pkg["org.readera"]["installed"] is True
    assert by_pkg["org.readera"]["label"] == "ReadEra"


def test_frame_preview1bit_modes(test_client):
    client, _, _ = test_client
    for mode in ("text", "dither"):
        r = client.get(f"/api/frame.png?preview1bit=1&renderMode={mode}")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/png"
        with Image.open(io.BytesIO(r.content)) as im:
            assert im.mode == "1"
            assert im.size == (480, 800)


def test_encrypted_capture_zero_plaintext_and_book_bce_roundtrip(test_client):
    client, fake_adb, cap_mgr = test_client
    priv, pub = bce.generate_p256_keypair()

    # Pre-compute expected 1-bit pixel buffers for frames 0 and 1.
    expected_page0, _, _, _ = bridge_app.encode_1bit_raw(fake_adb.frames[0], render_mode="text")
    expected_page1, _, _, _ = bridge_app.encode_1bit_raw(fake_adb.frames[1], render_mode="text")

    r = client.post(
        "/api/capture/start",
        json={
            "title": "Encrypted Sample",
            "author": "Jane Doe",
            "paceMs": 400,
            "maxPages": 2,
            "turnMethod": "tap_right",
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

    # Wait briefly for worker to capture page 1 and complete.
    deadline = time.monotonic() + 5.0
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
    # Confirm no secret key or plaintext hash leaked into manifest.
    manifest_text = (cap_mgr.cache_dir / job_id / "manifest.json").read_text()
    assert "bookKey" not in manifest_text
    assert "sha256" not in manifest["pages"][0]

    # Confirm ZERO plaintext PNGs or .z1b files exist anywhere in the job directory.
    job_dir = cap_mgr.cache_dir / job_id
    all_files = [p.relative_to(job_dir).as_posix() for p in job_dir.rglob("*") if p.is_file()]
    assert not any(f.endswith(".png") or f.endswith(".z1b") for f in all_files)
    assert "pages/page_000000.bcechunk" in all_files
    assert "pages/page_000001.bcechunk" in all_files

    # Plaintext page endpoint must reject encrypted jobs.
    r_plain = client.get(f"/api/capture/{job_id}/pages/0")
    assert r_plain.status_code == 409

    # Session key should have been wiped from RAM on completion.
    assert job_id not in cap_mgr._bce_sessions

    # Download assembled book.bce (works with zero keys in RAM!).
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

    # Clean delete.
    r_del = client.delete(f"/api/capture/{job_id}")
    assert r_del.status_code == 200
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

    # Invalid recipientPubKey rejected cleanly with 400.
    r_bad = client.post(
        "/api/bce/encrypt-epub",
        data={"recipientPubKey": "deadbeef", "title": "Bad"},
        files={"file": ("bad.epub", b"PK\x03\x04test", "application/epub+zip")},
    )
    assert r_bad.status_code == 400
