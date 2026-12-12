import asyncio
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import time
import zlib
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import Response, StreamingResponse
from PIL import Image
from pydantic import BaseModel, Field

try:
    from bridge import bce
except ImportError:
    import bce  # type: ignore[no-redef]

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("carrelcast-bridge")

ADB_TARGET = os.getenv("ADB_TARGET", "redroid-x4pro:5555").strip()
CACHE_DIR = Path(os.getenv("CACHE_DIR", "/data/cache"))
REMOTE_READER_TOKEN = (
    os.getenv("CARRELCAST_TOKEN", "").strip()
    or os.getenv("REMOTE_READER_TOKEN", "").strip()
)
DEFAULT_WIDTH = int(os.getenv("DEFAULT_WIDTH", "480"))
DEFAULT_HEIGHT = int(os.getenv("DEFAULT_HEIGHT", "800"))
DEFAULT_DPI = int(os.getenv("DEFAULT_DPI", "219"))
MAX_EPUB_UPLOAD_BYTES = int(os.getenv("MAX_EPUB_UPLOAD_BYTES", str(100 * 1024 * 1024)))

RenderMode = Literal["text", "dither"]

CORE_APPS = [
    {"id": "kindle", "label": "Kindle", "package": "com.amazon.kindle"},
    {"id": "kobo", "label": "Kobo", "package": "com.kobobooks.android"},
    {"id": "libby", "label": "Libby", "package": "com.overdrive.mobile.android.libby"},
    {"id": "aurora", "label": "Aurora Store", "package": "com.aurora.store"},
]

EXTRA_READER_LABELS: dict[str, tuple[str, str]] = {
    "com.google.android.apps.books": ("playbooks", "Google Play Books"),
    "com.barnesandnoble.nook": ("nook", "NOOK"),
    "com.hoopladigital.android": ("hoopla", "Hoopla"),
    "org.readera": ("readera", "ReadEra"),
    "com.flyersoft.moonreader": ("moonreader", "Moon+ Reader"),
    "com.flyersoft.moonreaderp": ("moonreader_pro", "Moon+ Reader Pro"),
    "com.scribd.app.reader0": ("everand", "Everand"),
    "com.everand.android": ("everand", "Everand"),
    "com.audible.application": ("audible", "Audible"),
    "org.koreader.launcher": ("koreader", "KOReader"),
    "com.storytel.app": ("storytel", "Storytel"),
    "org.fdroid.fdroid": ("fdroid", "F-Droid"),
}

JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
PACKAGE_RE = re.compile(r"^[A-Za-z0-9._]{2,128}$")
SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# 1-bit e-ink contrast LUT:
# - White-level clip: luminance >= 215 -> 255 (eliminates off-white/sepia paper speckles)
# - Dark boost: luminance <= 90 -> 0 (deep crisp text strokes)
# - Midtones (91..214): linear stretch across 0..255
_DARK_CLIP = 90
_WHITE_CLIP = 215
_CONTRAST_LUT: list[int] = [
    0
    if v <= _DARK_CLIP
    else (255 if v >= _WHITE_CLIP else round((v - _DARK_CLIP) * 255 / (_WHITE_CLIP - _DARK_CLIP)))
    for v in range(256)
]
# Clean text threshold LUT applied directly to 8-bit grayscale -> mode '1' (1=white, 0=black).
# Midpoint of [_DARK_CLIP, _WHITE_CLIP] is 152.5 -> raw luminance >= 153 becomes white (255).
_TEXT_THRESHOLD_LUT: list[int] = [255 if _CONTRAST_LUT[v] >= 128 else 0 for v in range(256)]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def clamp_float(value: float, low: float, high: float) -> float:
    return round(max(low, min(high, float(value))), 2)


def safe_download_stem(name: str, fallback: str = "book") -> str:
    cleaned = SAFE_FILENAME_RE.sub("_", (name or "").strip()).strip("._-")
    return (cleaned[:80] or fallback)


def verify_token_value(candidate: Optional[str]) -> bool:
    if not REMOTE_READER_TOKEN:
        return True
    if not candidate:
        return False
    return hmac.compare_digest(candidate, REMOTE_READER_TOKEN)


def extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


async def require_auth(authorization: Optional[str] = Header(default=None)) -> None:
    if not REMOTE_READER_TOKEN:
        return
    token = extract_bearer_token(authorization)
    if not verify_token_value(token):
        raise HTTPException(status_code=401, detail="Unauthorized")


# ---------------------------------------------------------------------------
# Imaging helpers (sharp white-clipped 1-bit e-ink packing + previews)
# ---------------------------------------------------------------------------

def png_to_1bit_image(png_bytes: bytes, render_mode: RenderMode = "text") -> Image.Image:
    """Convert PNG bytes to a 1-bit monochrome Pillow Image (1=white, 0=black).

    - `text` (default): applies white-level clip (>=215 -> 255), dark boost (<=90 -> 0),
      and a clean threshold for razor-sharp text with zero off-white paper speckles.
    - `dither`: applies the same white-level clip and dark boost so paper backgrounds
      stay spotless white, then Floyd-Steinberg dithers midtone illustrations.
    """
    with Image.open(io.BytesIO(png_bytes)) as img:
        gray = img.convert("L")
        if render_mode == "dither":
            stretched = gray.point(_CONTRAST_LUT)
            return stretched.convert("1", dither=Image.Dither.FLOYDSTEINBERG)
        return gray.point(_TEXT_THRESHOLD_LUT, mode="1")


def png_to_1bit_png(png_bytes: bytes, render_mode: RenderMode = "text") -> bytes:
    mono = png_to_1bit_image(png_bytes, render_mode=render_mode)
    buf = io.BytesIO()
    mono.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def png_to_jpeg(png_bytes: bytes, quality: int = 75) -> bytes:
    q = clamp_int(quality, 20, 95)
    with Image.open(io.BytesIO(png_bytes)) as img:
        rgb = img.convert("RGB")
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=q, optimize=True)
        return buf.getvalue()


def encode_1bit_raw(
    png_bytes: bytes,
    render_mode: RenderMode = "text",
) -> tuple[bytes, str, int, int]:
    """Convert PNG frame into MSB-first 1-bit packed bitmap (1=white, 0=black) in RAM.

    Returns (raw_1bit_bytes, sha256_hex, width, height) with no preview PNG created.
    Pillow mode '1' packs 8 pixels per byte, MSB-first, white=1, black=0,
    stride = ceil(width / 8), giving 48000 bytes for 480x800.
    """
    mono = png_to_1bit_image(png_bytes, render_mode=render_mode)
    width, height = mono.size
    raw_bytes = mono.tobytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return raw_bytes, digest, width, height


def encode_1bit_page(
    png_bytes: bytes,
    render_mode: RenderMode = "text",
) -> tuple[bytes, bytes, bytes, str, int, int]:
    """Convert PNG frame into legacy unencrypted capture outputs.

    Returns (z1b_bytes, raw_1bit_bytes, preview_png_bytes, sha256_hex, width, height).
    """
    mono = png_to_1bit_image(png_bytes, render_mode=render_mode)
    width, height = mono.size
    raw_bytes = mono.tobytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    z1b_bytes = zlib.compress(raw_bytes, level=6)
    preview_buf = io.BytesIO()
    mono.save(preview_buf, format="PNG", optimize=True)
    return z1b_bytes, raw_bytes, preview_buf.getvalue(), digest, width, height


# ---------------------------------------------------------------------------
# ADB manager
# ---------------------------------------------------------------------------

class AdbError(RuntimeError):
    pass


class AdbManager:
    def __init__(self, target: str) -> None:
        self.target = target
        self.connected = False
        self.keyguard_unlocked = False
        self.display: dict[str, Any] = {
            "width": DEFAULT_WIDTH,
            "height": DEFAULT_HEIGHT,
            "dpi": DEFAULT_DPI,
            "fontScale": 1.0,
        }
        self._connect_lock = asyncio.Lock()
        self._server_started: bool = False
        self._apps_cache: list[dict[str, Any]] = [
            {**app, "installed": False} for app in CORE_APPS
        ]
        self._apps_cache_ts: float = 0.0
        self._display_cache_ts: float = 0.0

    async def _run_adb(self, *args: str, timeout: float = 10.0) -> tuple[int, bytes, bytes]:
        proc = await asyncio.create_subprocess_exec(
            "adb",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise AdbError(f"adb timeout after {timeout}s: {' '.join(args[:4])}")
        return proc.returncode or 0, stdout, stderr

    async def unlock_and_keep_awake(self) -> bool:
        """Disable Android keyguard, dismiss lockscreen, and keep screen awake."""
        cmd = (
            "locksettings set-disabled true; "
            "wm dismiss-keyguard; "
            "svc power stayon true; "
            "settings put system screen_off_timeout 2147483647"
        )
        try:
            rc, out, err = await self._run_adb("-s", self.target, "shell", cmd, timeout=8.0)
            if rc == 0:
                self.keyguard_unlocked = True
                logger.info("Keyguard unlocked and keep-awake applied on %s", self.target)
                return True
            logger.warning(
                "unlock_and_keep_awake returned rc=%d: %s",
                rc,
                (err or out).decode("utf-8", errors="ignore").strip(),
            )
            return False
        except AdbError as exc:
            logger.warning("unlock_and_keep_awake failed: %s", exc)
            return False

    async def ensure_connected(self, force_reconnect: bool = False) -> bool:
        async with self._connect_lock:
            was_connected = self.connected
            if not self._server_started:
                try:
                    await self._run_adb("start-server", timeout=15.0)
                    self._server_started = True
                except AdbError as exc:
                    logger.warning("adb start-server failed: %s", exc)
            if not force_reconnect:
                if await self._is_device_online():
                    self.connected = True
                    if not was_connected or not self.keyguard_unlocked:
                        await self.unlock_and_keep_awake()
                    return True
            try:
                await self._run_adb("connect", self.target, timeout=10.0)
            except AdbError as exc:
                logger.warning("adb connect failed: %s", exc)
                self.connected = False
                self.keyguard_unlocked = False
                self._server_started = False
                try:
                    await self._run_adb("kill-server", timeout=5.0)
                except AdbError:
                    pass
                return False
            online = await self._is_device_online()
            self.connected = online
            if online:
                await self.unlock_and_keep_awake()
            else:
                self.keyguard_unlocked = False
            return online

    async def _is_device_online(self) -> bool:
        try:
            rc, out, _ = await self._run_adb("devices", timeout=4.0)
        except AdbError:
            return False
        if rc != 0:
            return False
        for line in out.decode("utf-8", errors="ignore").splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0] == self.target and parts[1] == "device":
                return True
        return False

    async def shell(self, command: str, timeout: float = 10.0) -> str:
        if not self.connected and not await self.ensure_connected():
            raise AdbError(f"ADB target {self.target} not connected")
        rc, out, err = await self._run_adb("-s", self.target, "shell", command, timeout=timeout)
        if rc != 0:
            err_text = err.decode("utf-8", errors="ignore").strip()
            if "not found" in err_text or "offline" in err_text or "closed" in err_text:
                self.connected = False
                self.keyguard_unlocked = False
            raise AdbError(
                f"adb shell failed (rc={rc}): {err_text or out.decode('utf-8', errors='ignore').strip()}"
            )
        return out.decode("utf-8", errors="ignore")

    async def screencap_png(self, timeout: float = 10.0) -> bytes:
        if not self.connected and not await self.ensure_connected():
            raise AdbError(f"ADB target {self.target} not connected")
        rc, out, err = await self._run_adb("-s", self.target, "exec-out", "screencap", "-p", timeout=timeout)
        if rc != 0 or not out.startswith(PNG_MAGIC):
            err_text = err.decode("utf-8", errors="ignore").strip()
            if "not found" in err_text or "offline" in err_text or "closed" in err_text:
                self.connected = False
                self.keyguard_unlocked = False
            raise AdbError(f"screencap failed (rc={rc}, bytes={len(out)}): {err_text}")
        return out

    async def refresh_display(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and self.connected and (now - self._display_cache_ts) < 5.0:
            return dict(self.display)
        if not await self.ensure_connected():
            return dict(self.display)
        try:
            raw = await self.shell(
                "wm size; echo __SEP__; wm density; echo __SEP__; settings get system font_scale",
                timeout=6.0,
            )
            parts = raw.split("__SEP__")
            if len(parts) >= 1:
                size_block = parts[0]
                m = re.search(r"Override size:\s*(\d+)x(\d+)", size_block) or re.search(
                    r"Physical size:\s*(\d+)x(\d+)", size_block
                )
                if m:
                    self.display["width"] = int(m.group(1))
                    self.display["height"] = int(m.group(2))
            if len(parts) >= 2:
                dpi_block = parts[1]
                m = re.search(r"Override density:\s*(\d+)", dpi_block) or re.search(
                    r"Physical density:\s*(\d+)", dpi_block
                )
                if m:
                    self.display["dpi"] = int(m.group(1))
            if len(parts) >= 3:
                fs_raw = parts[2].strip()
                if fs_raw and fs_raw.lower() != "null":
                    try:
                        self.display["fontScale"] = round(float(fs_raw), 2)
                    except ValueError:
                        pass
                else:
                    self.display["fontScale"] = 1.0
            self._display_cache_ts = now
        except AdbError as exc:
            logger.warning("refresh_display failed: %s", exc)
        return dict(self.display)

    async def get_reader_apps(self, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force and (now - self._apps_cache_ts) < 15.0:
            return [dict(a) for a in self._apps_cache]
        if not await self.ensure_connected():
            return [dict(a) for a in self._apps_cache]
        try:
            out = await self.shell("pm list packages; echo __THIRD__; pm list packages -3", timeout=8.0)
            blocks = out.split("__THIRD__")
            all_pkgs = {
                line.strip().removeprefix("package:")
                for line in blocks[0].splitlines()
                if line.strip().startswith("package:")
            }
            third_party_pkgs = sorted(
                {
                    line.strip().removeprefix("package:")
                    for line in (blocks[1].splitlines() if len(blocks) > 1 else [])
                    if line.strip().startswith("package:")
                }
            )

            apps: list[dict[str, Any]] = [
                {**app, "installed": app["package"] in all_pkgs}
                for app in CORE_APPS
            ]
            seen_pkgs = {app["package"] for app in CORE_APPS}

            for pkg in third_party_pkgs:
                if pkg in seen_pkgs:
                    continue
                seen_pkgs.add(pkg)
                if pkg in EXTRA_READER_LABELS:
                    app_id, label = EXTRA_READER_LABELS[pkg]
                else:
                    app_id = re.sub(r"[^A-Za-z0-9_]+", "_", pkg).strip("_").lower()
                    tail = pkg.rsplit(".", 1)[-1]
                    label = tail.replace("_", " ").replace("-", " ").title() or pkg
                apps.append(
                    {
                        "id": app_id,
                        "label": label,
                        "package": pkg,
                        "installed": True,
                    }
                )

            self._apps_cache = apps
            self._apps_cache_ts = now
        except AdbError as exc:
            logger.warning("get_reader_apps failed: %s", exc)
        return [dict(a) for a in self._apps_cache]

    async def set_text_size(
        self,
        font_scale: Optional[float] = None,
        dpi: Optional[int] = None,
        action: Optional[str] = None,
    ) -> dict[str, Any]:
        current = await self.refresh_display(force=True)
        target_scale: Optional[float] = None
        target_dpi: Optional[int] = None

        if action == "larger":
            target_scale = clamp_float(current["fontScale"] + 0.15, 0.7, 2.0)
        elif action == "smaller":
            target_scale = clamp_float(current["fontScale"] - 0.15, 0.7, 2.0)
        elif action == "reset":
            target_scale = 1.0
            target_dpi = DEFAULT_DPI

        if font_scale is not None:
            target_scale = clamp_float(font_scale, 0.7, 2.0)
        if dpi is not None:
            target_dpi = clamp_int(dpi, 120, 480)

        cmds: list[str] = []
        if target_scale is not None:
            cmds.append(f"settings put system font_scale {target_scale:.2f}")
        if target_dpi is not None:
            cmds.append(f"wm density {target_dpi}")

        if cmds:
            await self.shell(" && ".join(cmds), timeout=8.0)

        return await self.refresh_display(force=True)

    async def set_display_profile(self, width: int, height: int, dpi: int) -> dict[str, Any]:
        w = clamp_int(width, 240, 2560)
        h = clamp_int(height, 240, 2560)
        d = clamp_int(dpi, 120, 640)
        await self.shell(f"wm size {w}x{h} && wm density {d}", timeout=8.0)
        return await self.refresh_display(force=True)

    async def send_input(self, payload: dict[str, Any]) -> None:
        input_type = payload.get("type")
        if input_type == "tap":
            x = int(payload["x"])
            y = int(payload["y"])
            await self.shell(f"input tap {x} {y}", timeout=6.0)
        elif input_type == "swipe":
            x1 = int(payload["x1"])
            y1 = int(payload["y1"])
            x2 = int(payload["x2"])
            y2 = int(payload["y2"])
            dur = clamp_int(int(payload.get("durationMs", 250)), 10, 5000)
            await self.shell(f"input swipe {x1} {y1} {x2} {y2} {dur}", timeout=8.0)
        elif input_type == "key":
            keycode = clamp_int(int(payload["keycode"]), 0, 1000)
            await self.shell(f"input keyevent {keycode}", timeout=6.0)
        elif input_type == "text":
            text = str(payload.get("text", ""))
            if not text:
                return
            android_text = text.replace(" ", "%s")
            await self.shell(f"input text {shlex.quote(android_text)}", timeout=8.0)
        elif input_type == "launch":
            package = str(payload.get("package", "")).strip()
            if not PACKAGE_RE.fullmatch(package):
                raise ValueError(f"Invalid Android package name: {package}")
            resolved = await self.shell(f"pm resolve-activity --brief {package}", timeout=10.0)
            component = ""
            for line in reversed(resolved.splitlines()):
                cand = line.strip()
                if "/" in cand and not cand.startswith("priority="):
                    component = cand
                    break
            if component:
                await self.shell(f"am start -n {shlex.quote(component)}", timeout=20.0)
            else:
                await self.shell(
                    f"monkey -p {package} -c android.intent.category.LAUNCHER 1",
                    timeout=25.0,
                )
        else:
            raise ValueError(f"Unsupported input type: {input_type}")


# ---------------------------------------------------------------------------
# Capture Job Manager (supports BCE1 E2E encrypted capture + legacy unencrypted)
# ---------------------------------------------------------------------------

class CaptureManager:
    def __init__(self, adb: AdbManager, cache_dir: Path) -> None:
        self.adb = adb
        self.cache_dir = cache_dir
        self.ws_clients: int = 0
        self.active_job_id: Optional[str] = None
        self._worker_task: Optional[asyncio.Task[None]] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._stop_reason: str = "stopped"
        self._state_lock = asyncio.Lock()
        # In-RAM-only BCE sessions & duplicate-detection hashes (never persisted to disk).
        self._bce_sessions: dict[str, bce.BcePagebookSession] = {}
        self._last_plain_digest: dict[str, str] = {}

    def ensure_cache_dir(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _validate_job_id(self, job_id: str) -> Path:
        if not JOB_ID_RE.fullmatch(job_id):
            raise HTTPException(status_code=400, detail="Invalid jobId")
        job_dir = (self.cache_dir / job_id).resolve()
        if job_dir.parent != self.cache_dir.resolve():
            raise HTTPException(status_code=400, detail="Invalid jobId")
        return job_dir

    def _manifest_path(self, job_id: str) -> Path:
        return self._validate_job_id(job_id) / "manifest.json"

    def _read_manifest(self, job_id: str) -> dict[str, Any]:
        path = self._manifest_path(job_id)
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def _write_manifest(self, job_id: str, manifest: dict[str, Any]) -> None:
        job_dir = self._validate_job_id(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        path = job_dir / "manifest.json"
        tmp = job_dir / "manifest.json.tmp"
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)
        os.replace(tmp, path)

    def _release_ram_session(self, job_id: str) -> None:
        session = self._bce_sessions.pop(job_id, None)
        if session is not None:
            session.close()
        self._last_plain_digest.pop(job_id, None)

    @staticmethod
    def summarize_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
        encrypted = bool(manifest.get("encrypted", False))
        pages_captured = int(manifest.get("pagesCaptured", len(manifest.get("pages", []))))
        bce_ready = bool(manifest.get("bceReady", encrypted and pages_captured > 0))
        return {
            "jobId": manifest["jobId"],
            "title": manifest.get("title", ""),
            "author": manifest.get("author", ""),
            "status": manifest.get("status", "unknown"),
            "complete": bool(manifest.get("complete", False)),
            "encrypted": encrypted,
            "bceReady": bce_ready,
            "renderMode": manifest.get("renderMode", "text"),
            "width": manifest.get("width", DEFAULT_WIDTH),
            "height": manifest.get("height", DEFAULT_HEIGHT),
            "dpi": manifest.get("dpi", DEFAULT_DPI),
            "fontScale": manifest.get("fontScale", 1.0),
            "pagesCaptured": pages_captured,
            "createdAt": manifest.get("createdAt"),
            "updatedAt": manifest.get("updatedAt"),
        }

    def normalize_stale_jobs(self) -> None:
        """Mark any jobs left in 'capturing' across a restart as 'paused'."""
        if not self.cache_dir.is_dir():
            return
        for entry in self.cache_dir.iterdir():
            if not entry.is_dir() or not JOB_ID_RE.fullmatch(entry.name):
                continue
            mpath = entry / "manifest.json"
            if not mpath.is_file():
                continue
            try:
                with mpath.open("r", encoding="utf-8") as fh:
                    manifest = json.load(fh)
                if manifest.get("status") == "capturing":
                    manifest["status"] = "paused"
                    manifest["updatedAt"] = utc_now_iso()
                    self._write_manifest(entry.name, manifest)
            except Exception as exc:
                logger.warning("Failed to inspect manifest %s: %s", mpath, exc)

    @property
    def mode(self) -> Literal["idle", "interactive", "capturing"]:
        if self.ws_clients > 0:
            return "interactive"
        if self._worker_task is not None and not self._worker_task.done():
            return "capturing"
        return "idle"

    def get_active_capture_summary(self) -> Optional[dict[str, Any]]:
        if not self.active_job_id:
            return None
        try:
            manifest = self._read_manifest(self.active_job_id)
            return self.summarize_manifest(manifest)
        except HTTPException:
            return None

    def list_jobs(self) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        if not self.cache_dir.is_dir():
            return jobs
        for entry in self.cache_dir.iterdir():
            if not entry.is_dir() or not JOB_ID_RE.fullmatch(entry.name):
                continue
            mpath = entry / "manifest.json"
            if not mpath.is_file():
                continue
            try:
                with mpath.open("r", encoding="utf-8") as fh:
                    manifest = json.load(fh)
                jobs.append(self.summarize_manifest(manifest))
            except Exception as exc:
                logger.warning("Skipping corrupt manifest %s: %s", mpath, exc)
        jobs.sort(key=lambda j: j.get("createdAt") or "", reverse=True)
        return jobs

    async def enter_interactive(self) -> None:
        async with self._state_lock:
            self.ws_clients += 1
            if self._worker_task is not None and not self._worker_task.done():
                await self._signal_stop_locked("paused")

    async def leave_interactive(self) -> None:
        async with self._state_lock:
            self.ws_clients = max(0, self.ws_clients - 1)

    async def _signal_stop_locked(self, reason: str) -> None:
        self._stop_reason = reason
        if self._stop_event is not None:
            self._stop_event.set()
        task = self._worker_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._worker_task = None
        self._stop_event = None
        if reason != "paused":
            if self.active_job_id:
                self._release_ram_session(self.active_job_id)
            self.active_job_id = None

    def _save_legacy_page_files(
        self,
        job_id: str,
        index: int,
        z1b_bytes: bytes,
        preview_png: bytes,
    ) -> None:
        job_dir = self._validate_job_id(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / f"page_{index:05d}.z1b").write_bytes(z1b_bytes)
        (job_dir / f"page_{index:05d}.png").write_bytes(preview_png)

    def _save_encrypted_chunk(self, job_id: str, index: int, ct_with_tag: bytes) -> str:
        job_dir = self._validate_job_id(job_id)
        pages_dir = job_dir / "pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        rel_path = f"pages/page_{index:06d}.bcechunk"
        (job_dir / rel_path).write_bytes(ct_with_tag)
        return rel_path

    async def start_capture(
        self,
        title: Optional[str],
        pace_ms: int,
        max_pages: int,
        turn_method: Literal["volume_down", "tap_right"],
        *,
        author: Optional[str] = None,
        render_mode: RenderMode = "text",
        recipient_pub_key_hex: Optional[str] = None,
    ) -> dict[str, Any]:
        pace_ms = max(400, int(pace_ms))
        max_pages = max(0, int(max_pages))
        recipient_pub_bytes: Optional[bytes] = None
        if recipient_pub_key_hex is not None and recipient_pub_key_hex.strip():
            try:
                recipient_pub_bytes = bce.parse_recipient_pubkey_hex(recipient_pub_key_hex)
            except bce.BceError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

        async with self._state_lock:
            if self.ws_clients > 0:
                raise HTTPException(
                    status_code=409,
                    detail="Cannot start capture while an interactive stream client is connected",
                )
            if self._worker_task is not None and not self._worker_task.done():
                raise HTTPException(
                    status_code=409,
                    detail=f"Capture job already active: {self.active_job_id}",
                )

            if not await self.adb.ensure_connected():
                raise HTTPException(status_code=503, detail="ADB device is not connected")

            display = await self.adb.refresh_display(force=True)
            png_bytes = await self.adb.screencap_png()

            now = utc_now_iso()
            ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            job_id = f"{ts_slug}-{secrets.token_hex(3)}"
            job_title = (title or "").strip() or f"Capture {ts_slug}"
            job_author = (author or "").strip()
            single_page = max_pages == 1

            if recipient_pub_bytes is not None:
                # Encrypted BCE1 mode: convert + encrypt strictly in RAM; zero plaintext on disk.
                raw_bytes, digest, width, height = await asyncio.to_thread(
                    encode_1bit_raw, png_bytes, render_mode
                )
                session = bce.BcePagebookSession(
                    recipient_pub_bytes,
                    title=job_title,
                    author=job_author,
                    width=width,
                    height=height,
                    compress=True,
                )
                ct_with_tag, cipher_len, plain_len = session.encrypt_chunk(0, raw_bytes)
                rel_chunk_file = self._save_encrypted_chunk(job_id, 0, ct_with_tag)

                row_stride = (width + 7) // 8
                manifest: dict[str, Any] = {
                    "jobId": job_id,
                    "title": job_title,
                    "author": job_author,
                    "status": "completed" if single_page else "capturing",
                    "complete": single_page,
                    "encrypted": True,
                    "bceReady": True,
                    "renderMode": render_mode,
                    "width": width,
                    "height": height,
                    "dpi": display["dpi"],
                    "fontScale": display["fontScale"],
                    "paceMs": pace_ms,
                    "maxPages": max_pages,
                    "turnMethod": turn_method,
                    "bce": session.public_metadata(),
                    "pixelFormat": {
                        "encoding": "1bit_packed",
                        "bitOrder": "msb_first",
                        "whiteBit": 1,
                        "blackBit": 0,
                        "rowStrideBytes": row_stride,
                        "rawBytes": plain_len,
                        "compression": "zlib",
                    },
                    "pagesCaptured": 1,
                    "createdAt": now,
                    "updatedAt": now,
                    "pages": [
                        {
                            "index": 0,
                            "file": rel_chunk_file,
                            "cipherLen": cipher_len,
                            "plainLen": plain_len,
                            "bytes": len(ct_with_tag),
                        }
                    ],
                }
                self._write_manifest(job_id, manifest)

                if single_page:
                    session.close()
                else:
                    self._bce_sessions[job_id] = session
                    self._last_plain_digest[job_id] = digest
                    self.active_job_id = job_id
                    self._stop_event = asyncio.Event()
                    self._stop_reason = "stopped"
                    self._worker_task = asyncio.create_task(self._capture_worker(job_id))

                return self.summarize_manifest(manifest)

            # Legacy unencrypted mode (when recipientPubKey is omitted).
            z1b_bytes, raw_bytes, preview_png, digest, width, height = await asyncio.to_thread(
                encode_1bit_page, png_bytes, render_mode
            )
            self._save_legacy_page_files(job_id, 0, z1b_bytes, preview_png)

            row_stride = (width + 7) // 8
            manifest = {
                "jobId": job_id,
                "title": job_title,
                "author": job_author,
                "status": "completed" if single_page else "capturing",
                "complete": single_page,
                "encrypted": False,
                "bceReady": False,
                "renderMode": render_mode,
                "width": width,
                "height": height,
                "dpi": display["dpi"],
                "fontScale": display["fontScale"],
                "paceMs": pace_ms,
                "maxPages": max_pages,
                "turnMethod": turn_method,
                "pixelFormat": {
                    "encoding": "1bit_packed",
                    "bitOrder": "msb_first",
                    "whiteBit": 1,
                    "blackBit": 0,
                    "rowStrideBytes": row_stride,
                    "rawBytes": len(raw_bytes),
                    "compression": "zlib",
                },
                "pagesCaptured": 1,
                "createdAt": now,
                "updatedAt": now,
                "pages": [
                    {
                        "index": 0,
                        "sha256": digest,
                        "bytes": len(z1b_bytes),
                        "rawBytes": len(raw_bytes),
                    }
                ],
            }
            self._write_manifest(job_id, manifest)

            if not single_page:
                self.active_job_id = job_id
                self._stop_event = asyncio.Event()
                self._stop_reason = "stopped"
                self._worker_task = asyncio.create_task(self._capture_worker(job_id))

            return self.summarize_manifest(manifest)

    async def stop_active(self) -> dict[str, Any]:
        async with self._state_lock:
            job_id = self.active_job_id
            if not job_id:
                return {"ok": True, "stopped": False, "job": None}
            await self._signal_stop_locked("stopped")
            self._release_ram_session(job_id)
            manifest = self._read_manifest(job_id)
            if manifest.get("status") not in ("completed", "stopped"):
                manifest["status"] = "stopped"
                manifest["updatedAt"] = utc_now_iso()
                self._write_manifest(job_id, manifest)
            return {"ok": True, "stopped": True, "job": self.summarize_manifest(manifest)}

    async def pause_job(self, job_id: str) -> dict[str, Any]:
        async with self._state_lock:
            manifest = self._read_manifest(job_id)
            if self.active_job_id == job_id and self._worker_task and not self._worker_task.done():
                await self._signal_stop_locked("paused")
                manifest = self._read_manifest(job_id)
            elif manifest.get("status") == "capturing":
                manifest["status"] = "paused"
                manifest["updatedAt"] = utc_now_iso()
                self._write_manifest(job_id, manifest)
            return self.summarize_manifest(manifest)

    async def resume_job(self, job_id: str) -> dict[str, Any]:
        async with self._state_lock:
            if self.ws_clients > 0:
                raise HTTPException(
                    status_code=409,
                    detail="Cannot resume capture while an interactive stream client is connected",
                )
            if self._worker_task is not None and not self._worker_task.done():
                raise HTTPException(
                    status_code=409,
                    detail=f"Another capture job is active: {self.active_job_id}",
                )
            manifest = self._read_manifest(job_id)
            if manifest.get("complete"):
                return self.summarize_manifest(manifest)
            if manifest.get("encrypted") and job_id not in self._bce_sessions:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Encrypted capture key is no longer in RAM; "
                        "download book.bce or start a new capture job"
                    ),
                )
            if not await self.adb.ensure_connected():
                raise HTTPException(status_code=503, detail="ADB device is not connected")

            manifest["status"] = "capturing"
            manifest["updatedAt"] = utc_now_iso()
            self._write_manifest(job_id, manifest)

            self.active_job_id = job_id
            self._stop_event = asyncio.Event()
            self._stop_reason = "stopped"
            self._worker_task = asyncio.create_task(self._capture_worker(job_id))
            return self.summarize_manifest(manifest)

    async def delete_job(self, job_id: str) -> dict[str, Any]:
        async with self._state_lock:
            job_dir = self._validate_job_id(job_id)
            if not job_dir.exists():
                raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
            if self.active_job_id == job_id:
                await self._signal_stop_locked("stopped")
                self.active_job_id = None
            self._release_ram_session(job_id)
            shutil.rmtree(job_dir)
            return {"ok": True, "deleted": job_id}

    def get_manifest(self, job_id: str) -> dict[str, Any]:
        return self._read_manifest(job_id)

    def get_page_bytes(
        self,
        job_id: str,
        index: int,
        fmt: Literal["1bit_zlib", "1bit_raw", "png"],
    ) -> tuple[bytes, str]:
        job_dir = self._validate_job_id(job_id)
        if index < 0:
            raise HTTPException(status_code=400, detail="Invalid page index")
        manifest = self._read_manifest(job_id)
        if manifest.get("encrypted"):
            raise HTTPException(
                status_code=409,
                detail="Job is BCE1 encrypted (no plaintext pages on disk); use /book.bce",
            )
        if fmt == "png":
            path = job_dir / f"page_{index:05d}.png"
            if not path.is_file():
                raise HTTPException(status_code=404, detail="Page not found")
            return path.read_bytes(), "image/png"
        z1b_path = job_dir / f"page_{index:05d}.z1b"
        if not z1b_path.is_file():
            raise HTTPException(status_code=404, detail="Page not found")
        z1b_bytes = z1b_path.read_bytes()
        if fmt == "1bit_zlib":
            return z1b_bytes, "application/octet-stream"
        if fmt == "1bit_raw":
            return zlib.decompress(z1b_bytes), "application/octet-stream"
        raise HTTPException(status_code=400, detail=f"Unsupported format: {fmt}")

    def build_bce_stream(self, job_id: str) -> tuple[int, Any, str, int]:
        """Assemble a streaming BCE1 file from encrypted chunks on disk.

        Returns (content_length, chunk_iterator, download_filename, chunk_count).
        """
        job_dir = self._validate_job_id(job_id)
        manifest = self._read_manifest(job_id)
        if not manifest.get("encrypted"):
            raise HTTPException(status_code=400, detail="Capture job is not BCE1 encrypted")
        bce_meta = manifest.get("bce")
        if not isinstance(bce_meta, dict):
            raise HTTPException(status_code=500, detail="Missing BCE metadata in manifest")
        pages = manifest.get("pages") or []
        if not pages:
            raise HTTPException(status_code=409, detail="Capture job has no encrypted pages yet")

        chunk_entries: list[tuple[Path, int, int]] = []
        for idx, page in enumerate(pages):
            rel = page.get("file") or f"pages/page_{idx:06d}.bcechunk"
            chunk_path = (job_dir / rel).resolve()
            if not chunk_path.is_file() or job_dir.resolve() not in chunk_path.parents:
                raise HTTPException(status_code=404, detail=f"Missing encrypted chunk {idx}")
            chunk_entries.append((chunk_path, int(page["cipherLen"]), int(page["plainLen"])))

        compress = bool(bce_meta.get("compress", True))
        flags = (bce.FLAG_ZLIB if compress else 0) | (
            bce.FLAG_COMPLETE if manifest.get("complete") else 0
        )
        try:
            total_size, stream_iter = bce.assemble_bce_stream(
                payload_type=int(bce_meta.get("payloadType", bce.PAYLOAD_PAGEBOOK)),
                flags=flags,
                ephemeral_pub_key=bytes.fromhex(bce_meta["ephemeralPubKey"]),
                book_nonce_prefix=bytes.fromhex(bce_meta["bookNoncePrefix"]),
                wrapped_book_key=bytes.fromhex(bce_meta["wrappedBookKey"]),
                width=int(manifest.get("width", DEFAULT_WIDTH)),
                height=int(manifest.get("height", DEFAULT_HEIGHT)),
                original_size=0,
                title=str(manifest.get("title", "")),
                author=str(manifest.get("author", "")),
                chunk_entries=chunk_entries,
            )
        except (KeyError, ValueError, bce.BceError) as exc:
            raise HTTPException(status_code=500, detail=f"Failed to assemble BCE1 container: {exc}")

        stem = safe_download_stem(manifest.get("title") or job_id, fallback=job_id)
        return total_size, stream_iter, f"{stem}.bce", len(chunk_entries)

    async def _wait_interruptible(self, seconds: float) -> bool:
        """Sleep up to `seconds`; return True if stop was requested."""
        if self._stop_event is None:
            return True
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=max(0.05, seconds))
            return True
        except asyncio.TimeoutError:
            return False

    async def _turn_page(self, manifest: dict[str, Any]) -> None:
        method = manifest.get("turnMethod", "tap_right")
        if method == "volume_down":
            await self.adb.send_input({"type": "key", "keycode": 25})
        else:
            width = int(manifest.get("width", DEFAULT_WIDTH))
            height = int(manifest.get("height", DEFAULT_HEIGHT))
            tap_x = max(1, int(width * 0.88))
            tap_y = max(1, int(height * 0.50))
            await self.adb.send_input({"type": "tap", "x": tap_x, "y": tap_y})

    async def _capture_worker(self, job_id: str) -> None:
        logger.info("Capture worker started for job %s", job_id)
        manifest = self._read_manifest(job_id)
        encrypted = bool(manifest.get("encrypted", False))
        render_mode: RenderMode = "dither" if manifest.get("renderMode") == "dither" else "text"
        pace_s = max(0.4, float(manifest.get("paceMs", 1500)) / 1000.0)
        settle_s = min(0.6, max(0.25, pace_s * 0.35))
        max_pages = int(manifest.get("maxPages", 0))
        pages: list[dict[str, Any]] = manifest.setdefault("pages", [])
        if encrypted:
            last_digest = self._last_plain_digest.get(job_id, "")
        else:
            last_digest = pages[-1]["sha256"] if pages else ""
        duplicate_streak = 0
        final_status: Optional[str] = None

        try:
            while True:
                if max_pages > 0 and len(pages) >= max_pages:
                    final_status = "completed"
                    manifest["complete"] = True
                    break

                if await self._wait_interruptible(max(0.05, pace_s - settle_s)):
                    final_status = self._stop_reason
                    break

                if self.ws_clients > 0:
                    final_status = "paused"
                    break

                await self._turn_page(manifest)

                if await self._wait_interruptible(settle_s):
                    final_status = self._stop_reason
                    break

                if self.ws_clients > 0:
                    final_status = "paused"
                    break

                png_bytes = await self.adb.screencap_png()

                if encrypted:
                    session = self._bce_sessions.get(job_id)
                    if session is None:
                        raise RuntimeError("BCE encryption session missing from RAM")
                    raw_bytes, digest, width, height = await asyncio.to_thread(
                        encode_1bit_raw, png_bytes, render_mode
                    )
                    if digest == last_digest:
                        duplicate_streak += 1
                        logger.info(
                            "Encrypted job %s duplicate frame %d/2",
                            job_id,
                            duplicate_streak,
                        )
                        if duplicate_streak >= 2:
                            final_status = "completed"
                            manifest["complete"] = True
                            break
                        continue

                    duplicate_streak = 0
                    last_digest = digest
                    self._last_plain_digest[job_id] = digest
                    idx = len(pages)
                    ct_with_tag, cipher_len, plain_len = await asyncio.to_thread(
                        session.encrypt_chunk, idx, raw_bytes
                    )
                    rel_chunk_file = self._save_encrypted_chunk(job_id, idx, ct_with_tag)
                    pages.append(
                        {
                            "index": idx,
                            "file": rel_chunk_file,
                            "cipherLen": cipher_len,
                            "plainLen": plain_len,
                            "bytes": len(ct_with_tag),
                        }
                    )
                    manifest["width"] = width
                    manifest["height"] = height
                    manifest["pagesCaptured"] = len(pages)
                    manifest["bceReady"] = len(pages) > 0
                    manifest["updatedAt"] = utc_now_iso()
                    self._write_manifest(job_id, manifest)
                    logger.info(
                        "Encrypted job %s captured page %d (%d ciphertext bytes)",
                        job_id,
                        idx,
                        cipher_len,
                    )
                else:
                    z1b_bytes, raw_bytes, preview_png, digest, width, height = await asyncio.to_thread(
                        encode_1bit_page, png_bytes, render_mode
                    )
                    if digest == last_digest:
                        duplicate_streak += 1
                        logger.info(
                            "Job %s duplicate frame %d/2 (sha256=%s)",
                            job_id,
                            duplicate_streak,
                            digest[:12],
                        )
                        if duplicate_streak >= 2:
                            final_status = "completed"
                            manifest["complete"] = True
                            break
                        continue

                    duplicate_streak = 0
                    last_digest = digest
                    idx = len(pages)
                    self._save_legacy_page_files(job_id, idx, z1b_bytes, preview_png)
                    pages.append(
                        {
                            "index": idx,
                            "sha256": digest,
                            "bytes": len(z1b_bytes),
                            "rawBytes": len(raw_bytes),
                        }
                    )
                    manifest["width"] = width
                    manifest["height"] = height
                    manifest["pagesCaptured"] = len(pages)
                    manifest["updatedAt"] = utc_now_iso()
                    self._write_manifest(job_id, manifest)
                    logger.info("Job %s captured page %d (%d z1b bytes)", job_id, idx, len(z1b_bytes))

        except asyncio.CancelledError:
            final_status = self._stop_reason or "stopped"
            raise
        except Exception as exc:
            logger.exception("Capture worker failed for job %s: %s", job_id, exc)
            manifest["error"] = str(exc)
            final_status = "error"
        finally:
            manifest["status"] = final_status or "stopped"
            manifest["pagesCaptured"] = len(pages)
            if encrypted:
                manifest["bceReady"] = len(pages) > 0
            manifest["updatedAt"] = utc_now_iso()
            try:
                self._write_manifest(job_id, manifest)
            except Exception as exc:
                logger.error("Failed writing final manifest for %s: %s", job_id, exc)
            if manifest["status"] in ("completed", "stopped", "error"):
                self._release_ram_session(job_id)
                if self.active_job_id == job_id:
                    self.active_job_id = None
            logger.info(
                "Capture worker finished for job %s: status=%s pages=%d encrypted=%s",
                job_id,
                manifest["status"],
                manifest["pagesCaptured"],
                encrypted,
            )


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class InputRequest(BaseModel):
    type: Literal["tap", "swipe", "key", "text", "launch"]
    x: Optional[int] = None
    y: Optional[int] = None
    x1: Optional[int] = None
    y1: Optional[int] = None
    x2: Optional[int] = None
    y2: Optional[int] = None
    durationMs: int = 250
    keycode: Optional[int] = None
    text: Optional[str] = None
    package: Optional[str] = None


class TextSizeRequest(BaseModel):
    fontScale: Optional[float] = None
    dpi: Optional[int] = None
    action: Optional[Literal["larger", "smaller", "reset"]] = None


class DisplayProfileRequest(BaseModel):
    width: int = Field(..., ge=240, le=2560)
    height: int = Field(..., ge=240, le=2560)
    dpi: int = Field(..., ge=120, le=640)


class CaptureStartRequest(BaseModel):
    title: Optional[str] = None
    author: Optional[str] = None
    paceMs: int = Field(default=1500, ge=400, le=60000)
    maxPages: int = Field(default=0, ge=0, le=10000)
    turnMethod: Literal["volume_down", "tap_right"] = "tap_right"
    renderMode: RenderMode = "text"
    recipientPubKey: Optional[str] = None


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

adb_manager = AdbManager(ADB_TARGET)
capture_manager = CaptureManager(adb_manager, CACHE_DIR)
_reconnect_task: Optional[asyncio.Task[None]] = None


async def _adb_keepalive_loop() -> None:
    while True:
        try:
            connected = await adb_manager.ensure_connected()
            if connected:
                await adb_manager.refresh_display()
        except Exception as exc:
            logger.debug("ADB keepalive error: %s", exc)
        await asyncio.sleep(10.0 if adb_manager.connected else 3.0)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _reconnect_task
    capture_manager.ensure_cache_dir()
    capture_manager.normalize_stale_jobs()
    _reconnect_task = asyncio.create_task(_adb_keepalive_loop())
    logger.info(
        "carrelcast-bridge started (target=%s, cache=%s, auth=%s)",
        ADB_TARGET,
        CACHE_DIR,
        "enabled" if REMOTE_READER_TOKEN else "disabled",
    )
    try:
        yield
    finally:
        if _reconnect_task is not None:
            _reconnect_task.cancel()
            try:
                await _reconnect_task
            except asyncio.CancelledError:
                pass
        await capture_manager.stop_active()


app = FastAPI(title="CarrelCast Bridge", version="2.0.0", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "service": "carrelcast",
        "adbConnected": adb_manager.connected,
        "keyguardUnlocked": adb_manager.keyguard_unlocked,
        "mode": capture_manager.mode,
        "display": dict(adb_manager.display),
        "activeCapture": capture_manager.get_active_capture_summary(),
    }


@app.get("/api/status", dependencies=[Depends(require_auth)])
async def api_status() -> dict[str, Any]:
    connected = await adb_manager.ensure_connected()
    display = await adb_manager.refresh_display() if connected else dict(adb_manager.display)
    apps = (
        await adb_manager.get_reader_apps()
        if connected
        else [{**a, "installed": False} for a in CORE_APPS]
    )
    return {
        "ok": True,
        "service": "carrelcast",
        "adbConnected": connected,
        "keyguardUnlocked": adb_manager.keyguard_unlocked,
        "mode": capture_manager.mode,
        "display": display,
        "apps": apps,
        "activeCapture": capture_manager.get_active_capture_summary(),
        "jobs": capture_manager.list_jobs(),
    }


@app.get("/api/frame.png", dependencies=[Depends(require_auth)])
async def api_frame_png(
    preview1bit: int = Query(default=0, ge=0, le=1),
    renderMode: RenderMode = Query(default="text"),
) -> Response:
    try:
        png_bytes = await adb_manager.screencap_png()
    except AdbError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if preview1bit:
        png_bytes = await asyncio.to_thread(png_to_1bit_png, png_bytes, renderMode)
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/input", dependencies=[Depends(require_auth)])
async def api_input(req: InputRequest) -> dict[str, Any]:
    payload = req.model_dump(exclude_none=True)
    try:
        await adb_manager.send_input(payload)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except AdbError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"ok": True, "type": req.type}


@app.post("/api/display/text-size", dependencies=[Depends(require_auth)])
async def api_display_text_size(req: TextSizeRequest) -> dict[str, Any]:
    try:
        display = await adb_manager.set_text_size(
            font_scale=req.fontScale,
            dpi=req.dpi,
            action=req.action,
        )
    except AdbError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"ok": True, "display": display}


@app.post("/api/display/profile", dependencies=[Depends(require_auth)])
async def api_display_profile(req: DisplayProfileRequest) -> dict[str, Any]:
    try:
        display = await adb_manager.set_display_profile(req.width, req.height, req.dpi)
    except AdbError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"ok": True, "display": display}


@app.post("/api/capture/start", dependencies=[Depends(require_auth)])
async def api_capture_start(req: CaptureStartRequest) -> dict[str, Any]:
    try:
        return await capture_manager.start_capture(
            title=req.title,
            pace_ms=req.paceMs,
            max_pages=req.maxPages,
            turn_method=req.turnMethod,
            author=req.author,
            render_mode=req.renderMode,
            recipient_pub_key_hex=req.recipientPubKey,
        )
    except AdbError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/api/capture/stop", dependencies=[Depends(require_auth)])
async def api_capture_stop() -> dict[str, Any]:
    return await capture_manager.stop_active()


@app.post("/api/capture/{job_id}/pause", dependencies=[Depends(require_auth)])
async def api_capture_pause(job_id: str) -> dict[str, Any]:
    return await capture_manager.pause_job(job_id)


@app.post("/api/capture/{job_id}/resume", dependencies=[Depends(require_auth)])
async def api_capture_resume(job_id: str) -> dict[str, Any]:
    return await capture_manager.resume_job(job_id)


@app.get("/api/capture/jobs", dependencies=[Depends(require_auth)])
async def api_capture_jobs() -> dict[str, Any]:
    return {"jobs": capture_manager.list_jobs()}


@app.get("/api/capture/{job_id}/manifest", dependencies=[Depends(require_auth)])
async def api_capture_manifest(job_id: str) -> dict[str, Any]:
    return capture_manager.get_manifest(job_id)


@app.get("/api/capture/{job_id}/book.bce", dependencies=[Depends(require_auth)])
async def api_capture_book_bce(job_id: str) -> StreamingResponse:
    total_size, stream_iter, filename, chunk_count = capture_manager.build_bce_stream(job_id)
    return StreamingResponse(
        stream_iter,
        media_type="application/octet-stream",
        headers={
            "Content-Length": str(total_size),
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-BCE-Version": "1",
            "X-BCE-Payload-Type": "pagebook",
            "X-BCE-Chunks": str(chunk_count),
        },
    )


@app.get("/api/capture/{job_id}/pages/{index}", dependencies=[Depends(require_auth)])
async def api_capture_page(
    job_id: str,
    index: int,
    format: Literal["1bit_zlib", "1bit_raw", "png"] = Query(default="1bit_zlib"),
) -> Response:
    data, media_type = capture_manager.get_page_bytes(job_id, index, format)
    return Response(
        content=data,
        media_type=media_type,
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Page-Format": format,
        },
    )


@app.delete("/api/capture/{job_id}", dependencies=[Depends(require_auth)])
async def api_capture_delete(job_id: str) -> dict[str, Any]:
    return await capture_manager.delete_job(job_id)


@app.post("/api/bce/encrypt-epub", dependencies=[Depends(require_auth)])
async def api_bce_encrypt_epub(
    file: UploadFile = File(...),
    recipientPubKey: str = Form(...),
    title: str = Form(default=""),
    author: str = Form(default=""),
    compress: bool = Form(default=False),
) -> Response:
    try:
        recipient_pub_bytes = bce.parse_recipient_pubkey_hex(recipientPubKey)
    except bce.BceError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    epub_bytes = await file.read(MAX_EPUB_UPLOAD_BYTES + 1)
    if not epub_bytes:
        raise HTTPException(status_code=400, detail="Uploaded EPUB file is empty")
    if len(epub_bytes) > MAX_EPUB_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"EPUB exceeds maximum size of {MAX_EPUB_UPLOAD_BYTES} bytes",
        )

    effective_title = title.strip() or Path(file.filename or "book").stem or "Untitled"
    effective_author = author.strip()

    try:
        bce_bytes = await asyncio.to_thread(
            bce.encrypt_epub,
            epub_bytes,
            recipient_pub_bytes,
            title=effective_title,
            author=effective_author,
            compress=compress,
        )
    except bce.BceError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    chunk_count = (len(epub_bytes) + bce.DEFAULT_EPUB_CHUNK_SIZE - 1) // bce.DEFAULT_EPUB_CHUNK_SIZE
    filename = f"{safe_download_stem(effective_title, fallback='book')}.bce"
    return Response(
        content=bce_bytes,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-BCE-Version": "1",
            "X-BCE-Payload-Type": "epub",
            "X-BCE-Chunks": str(chunk_count),
            "X-BCE-Original-Size": str(len(epub_bytes)),
        },
    )


@app.websocket("/api/stream")
async def ws_stream(
    websocket: WebSocket,
    format: Literal["jpeg", "png"] = Query(default="jpeg"),
    quality: int = Query(default=75, ge=20, le=95),
    fps: float = Query(default=4.0, ge=0.5, le=15.0),
    preview1bit: int = Query(default=0, ge=0, le=1),
    renderMode: RenderMode = Query(default="text"),
    token: Optional[str] = Query(default=None),
) -> None:
    if REMOTE_READER_TOKEN:
        header_token = extract_bearer_token(websocket.headers.get("authorization"))
        if not verify_token_value(token or header_token):
            await websocket.close(code=4401, reason="Unauthorized")
            return

    await websocket.accept()
    await capture_manager.enter_interactive()

    stream_opts: dict[str, Any] = {
        "format": format,
        "quality": quality,
        "fps": fps,
        "preview1bit": bool(preview1bit),
        "renderMode": renderMode,
    }

    async def frame_sender() -> None:
        while True:
            t0 = time.monotonic()
            try:
                png_bytes = await adb_manager.screencap_png(timeout=6.0)
                if stream_opts["preview1bit"]:
                    payload = await asyncio.to_thread(
                        png_to_1bit_png, png_bytes, stream_opts["renderMode"]
                    )
                elif stream_opts["format"] == "png":
                    payload = png_bytes
                else:
                    payload = await asyncio.to_thread(
                        png_to_jpeg, png_bytes, int(stream_opts["quality"])
                    )
                await websocket.send_bytes(payload)
            except AdbError as exc:
                await websocket.send_json({"type": "error", "detail": str(exc)})
                await asyncio.sleep(1.0)
                continue
            interval = 1.0 / max(0.5, min(15.0, float(stream_opts["fps"])))
            elapsed = time.monotonic() - t0
            await asyncio.sleep(max(0.02, interval - elapsed))

    async def input_receiver() -> None:
        while True:
            raw_msg = await websocket.receive_text()
            try:
                msg = json.loads(raw_msg)
                if not isinstance(msg, dict):
                    raise ValueError("Message must be a JSON object")
                if msg.get("type") == "settings":
                    if "fps" in msg:
                        stream_opts["fps"] = max(0.5, min(15.0, float(msg["fps"])))
                    if "quality" in msg:
                        stream_opts["quality"] = clamp_int(int(msg["quality"]), 20, 95)
                    if "format" in msg and msg["format"] in ("jpeg", "png"):
                        stream_opts["format"] = msg["format"]
                    if "preview1bit" in msg:
                        stream_opts["preview1bit"] = bool(int(msg["preview1bit"]))
                    if "renderMode" in msg and msg["renderMode"] in ("text", "dither"):
                        stream_opts["renderMode"] = msg["renderMode"]
                    continue
                await adb_manager.send_input(msg)
            except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                await websocket.send_json({"type": "error", "detail": str(exc)})
            except AdbError as exc:
                await websocket.send_json({"type": "error", "detail": str(exc)})

    sender_task = asyncio.create_task(frame_sender())
    receiver_task = asyncio.create_task(input_receiver())
    try:
        done, pending = await asyncio.wait(
            {sender_task, receiver_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in done:
            exc = task.exception()
            if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                logger.debug("WS stream ended with exception: %s", exc)
    except WebSocketDisconnect:
        pass
    finally:
        for task in (sender_task, receiver_task):
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, WebSocketDisconnect, Exception):
                    pass
        await capture_manager.leave_interactive()
