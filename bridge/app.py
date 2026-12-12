import asyncio
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import shutil
import time
import zlib
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import urlparse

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
logger = logging.getLogger("carrelcast")

PROFILE_DIR = Path(os.getenv("PROFILE_DIR", "/data/profile"))
CACHE_DIR = Path(os.getenv("CACHE_DIR", "/data/cache"))
REMOTE_READER_TOKEN = (
    os.getenv("CARRELCAST_TOKEN", "").strip()
    or os.getenv("REMOTE_READER_TOKEN", "").strip()
)
DEFAULT_WIDTH = int(os.getenv("DEFAULT_WIDTH", "480"))
DEFAULT_HEIGHT = int(os.getenv("DEFAULT_HEIGHT", "800"))
DEFAULT_DPI = int(os.getenv("DEFAULT_DPI", "219"))
MAX_EPUB_UPLOAD_BYTES = int(os.getenv("MAX_EPUB_UPLOAD_BYTES", str(100 * 1024 * 1024)))
DEFAULT_USER_AGENT = os.getenv(
    "BROWSER_USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
).strip()
START_URL = os.getenv("START_URL", "").strip()

RenderMode = Literal["text", "dither"]
TurnMethod = Literal["arrow_right", "volume_down", "tap_right"]

DEFAULT_SITES: list[dict[str, str]] = [
    {
        "id": "kindle",
        "label": "Kindle Cloud Reader",
        "url": "https://read.amazon.com",
        "turnMethod": "arrow_right",
    },
    {
        "id": "libby",
        "label": "Libby",
        "url": "https://libbyapp.com",
        "turnMethod": "arrow_right",
    },
    {
        "id": "gutenberg",
        "label": "Project Gutenberg",
        "url": "https://www.gutenberg.org",
        "turnMethod": "tap_right",
    },
    {
        "id": "archive",
        "label": "Internet Archive",
        "url": "https://archive.org/details/texts",
        "turnMethod": "arrow_right",
    },
]

# Backward-compatibility aliases if an older client sends Android package names.
LEGACY_PACKAGE_TO_SITE: dict[str, str] = {
    "com.amazon.kindle": "kindle",
    "com.overdrive.mobile.android.libby": "libby",
}

ANDROID_KEYCODE_TO_PLAYWRIGHT: dict[int, str] = {
    19: "ArrowUp",
    20: "ArrowDown",
    21: "ArrowLeft",
    22: "ArrowRight",
    24: "ArrowLeft",
    25: "ArrowRight",
    61: "Tab",
    62: "Space",
    66: "Enter",
    67: "Backspace",
    92: "PageUp",
    93: "PageDown",
    111: "Escape",
    112: "Delete",
}

JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
KEY_NAME_RE = re.compile(r"^[A-Za-z0-9_+.-]{1,32}$")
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

_INIT_SCRIPT = """
(() => {
  try {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  } catch (_) {}
  const applyZoom = async () => {
    try {
      if (typeof window.__carrelcastGetZoom === 'function') {
        const z = await window.__carrelcastGetZoom();
        if (document.documentElement && z) {
          document.documentElement.style.zoom = String(z);
        }
      }
    } catch (_) {}
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', applyZoom, { once: true });
  } else {
    applyZoom();
  }
})();
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def clamp_float(value: float, low: float, high: float) -> float:
    return round(max(low, min(high, float(value))), 2)


def safe_download_stem(name: str, fallback: str = "book") -> str:
    cleaned = SAFE_FILENAME_RE.sub("_", (name or "").strip()).strip("._-")
    return cleaned[:80] or fallback


def validate_http_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("URL must not be empty")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Only http:// and https:// URLs are supported: {cleaned}")
    return cleaned


def load_sites_config(raw_json: Optional[str] = None) -> list[dict[str, str]]:
    text = (raw_json if raw_json is not None else os.getenv("SITES_JSON", "")).strip()
    if not text:
        return [dict(s) for s in DEFAULT_SITES]
    try:
        parsed = json.loads(text)
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("SITES_JSON must be a non-empty JSON array")
        valid: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        for item in parsed:
            if not isinstance(item, dict):
                continue
            site_id = str(item.get("id", "")).strip().lower()
            label = str(item.get("label", "")).strip()
            url = validate_http_url(str(item.get("url", "")))
            turn = str(item.get("turnMethod", "arrow_right")).strip()
            if turn not in ("arrow_right", "volume_down", "tap_right"):
                turn = "arrow_right"
            if not site_id or not label or site_id in seen_ids:
                continue
            seen_ids.add(site_id)
            valid.append(
                {
                    "id": site_id,
                    "label": label,
                    "url": url,
                    "turnMethod": turn,
                }
            )
        if valid:
            return valid
    except Exception as exc:
        logger.warning("Invalid SITES_JSON (%s); falling back to default sites", exc)
    return [dict(s) for s in DEFAULT_SITES]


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
# Persistent Playwright / Chromium manager
# ---------------------------------------------------------------------------

class BrowserError(RuntimeError):
    pass


class BrowserManager:
    def __init__(
        self,
        profile_dir: Path,
        *,
        sites: Optional[list[dict[str, str]]] = None,
        user_agent: str = DEFAULT_USER_AGENT,
        start_url: str = START_URL,
    ) -> None:
        self.profile_dir = profile_dir
        self.sites: list[dict[str, str]] = (
            [dict(s) for s in sites] if sites is not None else load_sites_config()
        )
        self.user_agent = user_agent
        self.start_url = start_url.strip() or (
            self.sites[0]["url"] if self.sites else "https://read.amazon.com"
        )
        self.ready = False
        self.display: dict[str, Any] = {
            "width": DEFAULT_WIDTH,
            "height": DEFAULT_HEIGHT,
            "dpi": DEFAULT_DPI,
            "fontScale": 1.0,
        }
        self.current_url: str = ""
        self.page_title: str = ""
        self._lifecycle_lock = asyncio.Lock()
        self._playwright: Any = None
        self._context: Any = None
        self._page: Any = None

    @property
    def effective_zoom(self) -> float:
        scale = float(self.display.get("fontScale", 1.0))
        dpi = int(self.display.get("dpi", DEFAULT_DPI))
        return round(max(0.5, min(3.0, scale * (dpi / float(DEFAULT_DPI)))), 3)

    def get_sites(self) -> list[dict[str, str]]:
        return [dict(s) for s in self.sites]

    def get_apps(self) -> list[dict[str, Any]]:
        return [
            {
                "id": s["id"],
                "label": s["label"],
                "package": s["url"],
                "url": s["url"],
                "installed": True,
                "turnMethod": s["turnMethod"],
            }
            for s in self.sites
        ]

    def resolve_launch_target(self, target: str) -> str:
        cleaned = (target or "").strip()
        if not cleaned:
            raise ValueError("Launch target must not be empty")
        lowered = cleaned.lower()
        mapped_id = LEGACY_PACKAGE_TO_SITE.get(lowered, lowered)
        for site in self.sites:
            if site["id"].lower() == mapped_id:
                return site["url"]
        if lowered.startswith("http://") or lowered.startswith("https://"):
            return validate_http_url(cleaned)
        raise ValueError(f"Unknown reader site or invalid URL: {cleaned}")

    def _cleanup_stale_locks(self) -> None:
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            lock_path = self.profile_dir / name
            if os.path.lexists(lock_path):
                try:
                    os.unlink(lock_path)
                except OSError as exc:
                    logger.debug("Could not remove stale %s: %s", lock_path, exc)

    def _on_new_page(self, page: Any) -> None:
        self._page = page
        try:
            asyncio.get_running_loop().create_task(self._configure_new_page(page))
        except RuntimeError:
            pass

    async def _configure_new_page(self, page: Any) -> None:
        try:
            await page.set_viewport_size(
                {"width": int(self.display["width"]), "height": int(self.display["height"])}
            )
            await self._apply_zoom(page)
            await self.refresh_page_meta()
        except Exception as exc:
            logger.debug("Configure new page failed: %s", exc)

    async def _ensure_active_page(self) -> Any:
        if self._context is None:
            raise BrowserError("Browser context is not initialized")
        if self._page is not None and not self._page.is_closed():
            return self._page
        open_pages = [p for p in self._context.pages if not p.is_closed()]
        if open_pages:
            self._page = open_pages[-1]
        else:
            self._page = await self._context.new_page()
            await self._page.set_viewport_size(
                {"width": int(self.display["width"]), "height": int(self.display["height"])}
            )
        return self._page

    async def _teardown_locked(self) -> None:
        self.ready = False
        self._page = None
        ctx = self._context
        self._context = None
        if ctx is not None:
            try:
                await ctx.close()
            except Exception as exc:
                logger.debug("Error closing browser context: %s", exc)
        pw = self._playwright
        self._playwright = None
        if pw is not None:
            try:
                await pw.stop()
            except Exception as exc:
                logger.debug("Error stopping playwright: %s", exc)

    async def ensure_ready(self, force_restart: bool = False) -> bool:
        async with self._lifecycle_lock:
            if not force_restart and self.ready and self._context is not None:
                try:
                    await self._ensure_active_page()
                    return True
                except Exception as exc:
                    logger.warning("Browser context became unhealthy (%s); restarting", exc)

            await self._teardown_locked()
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:
                logger.error("Playwright is not installed: %s", exc)
                return False

            try:
                self.profile_dir.mkdir(parents=True, exist_ok=True)
                self._cleanup_stale_locks()
                self._playwright = await async_playwright().start()
                self._context = await self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    headless=True,
                    viewport={
                        "width": int(self.display["width"]),
                        "height": int(self.display["height"]),
                    },
                    device_scale_factor=1,
                    user_agent=self.user_agent,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--no-first-run",
                        "--no-default-browser-check",
                    ],
                    ignore_default_args=["--enable-automation"],
                )
                await self._context.expose_function(
                    "__carrelcastGetZoom",
                    lambda: self.effective_zoom,
                )
                await self._context.add_init_script(_INIT_SCRIPT)
                self._context.on("page", self._on_new_page)

                if self._context.pages:
                    self._page = self._context.pages[0]
                else:
                    self._page = await self._context.new_page()

                await self._page.set_viewport_size(
                    {"width": int(self.display["width"]), "height": int(self.display["height"])}
                )
                self.ready = True

                cur_url = (self._page.url or "").strip()
                if not cur_url or cur_url == "about:blank":
                    try:
                        await self._page.goto(
                            self.start_url,
                            wait_until="domcontentloaded",
                            timeout=30000,
                        )
                    except Exception as nav_exc:
                        logger.warning(
                            "Initial navigation to %s did not finish cleanly: %s",
                            self.start_url,
                            nav_exc,
                        )
                await self._apply_zoom(self._page)
                await self.refresh_page_meta()
                logger.info(
                    "Persistent Chromium ready (profile=%s, viewport=%dx%d, url=%s)",
                    self.profile_dir,
                    self.display["width"],
                    self.display["height"],
                    self.current_url or "about:blank",
                )
                return True
            except Exception as exc:
                logger.exception("Failed launching persistent Chromium: %s", exc)
                await self._teardown_locked()
                return False

    async def close(self) -> None:
        async with self._lifecycle_lock:
            await self._teardown_locked()

    async def _require_page(self) -> Any:
        if not self.ready or self._context is None:
            if not await self.ensure_ready():
                raise BrowserError("Chromium browser is not ready")
        try:
            return await self._ensure_active_page()
        except Exception as exc:
            self.ready = False
            raise BrowserError(f"Browser page unavailable: {exc}") from exc

    async def _apply_zoom(self, page: Any) -> None:
        zoom = self.effective_zoom
        try:
            await page.evaluate(
                "(z) => { if (document.documentElement) document.documentElement.style.zoom = String(z); }",
                zoom,
            )
        except Exception as exc:
            logger.debug("Zoom evaluation skipped: %s", exc)

    async def refresh_page_meta(self) -> tuple[str, str]:
        if not self.ready or self._page is None:
            return self.current_url, self.page_title
        try:
            page = await self._ensure_active_page()
            self.current_url = page.url or ""
            try:
                self.page_title = await asyncio.wait_for(page.title(), timeout=2.0)
            except Exception:
                pass
        except Exception:
            pass
        return self.current_url, self.page_title

    def cached_url(self) -> str:
        if self._page is not None:
            try:
                if not self._page.is_closed() and self._page.url:
                    self.current_url = self._page.url
            except Exception:
                pass
        return self.current_url

    async def screenshot_png(self, timeout: float = 10.0) -> bytes:
        page = await self._require_page()
        try:
            data = await page.screenshot(type="png", timeout=int(timeout * 1000))
        except Exception as exc:
            raise BrowserError(f"Browser PNG screenshot failed: {exc}") from exc
        if not data or not data.startswith(PNG_MAGIC):
            raise BrowserError("Browser screenshot returned invalid PNG data")
        return data

    async def screenshot_jpeg(self, quality: int = 75, timeout: float = 10.0) -> bytes:
        page = await self._require_page()
        q = clamp_int(quality, 20, 95)
        try:
            data = await page.screenshot(type="jpeg", quality=q, timeout=int(timeout * 1000))
        except Exception as exc:
            raise BrowserError(f"Browser JPEG screenshot failed: {exc}") from exc
        if not data:
            raise BrowserError("Browser screenshot returned empty JPEG data")
        return data

    async def set_text_size(
        self,
        font_scale: Optional[float] = None,
        dpi: Optional[int] = None,
        action: Optional[str] = None,
    ) -> dict[str, Any]:
        target_scale: float = float(self.display["fontScale"])
        target_dpi: int = int(self.display["dpi"])

        if action == "larger":
            target_scale = clamp_float(target_scale + 0.15, 0.70, 2.00)
        elif action == "smaller":
            target_scale = clamp_float(target_scale - 0.15, 0.70, 2.00)
        elif action == "reset":
            target_scale = 1.0
            target_dpi = DEFAULT_DPI

        if font_scale is not None:
            target_scale = clamp_float(font_scale, 0.70, 2.00)
        if dpi is not None:
            target_dpi = clamp_int(dpi, 120, 480)

        self.display["fontScale"] = target_scale
        self.display["dpi"] = target_dpi

        page = await self._require_page()
        await self._apply_zoom(page)
        return dict(self.display)

    async def set_display_profile(self, width: int, height: int, dpi: int) -> dict[str, Any]:
        w = clamp_int(width, 240, 2560)
        h = clamp_int(height, 240, 2560)
        d = clamp_int(dpi, 120, 640)
        self.display["width"] = w
        self.display["height"] = h
        self.display["dpi"] = d

        page = await self._require_page()
        try:
            await page.set_viewport_size({"width": w, "height": h})
        except Exception as exc:
            raise BrowserError(f"Viewport resize failed: {exc}") from exc
        await self._apply_zoom(page)
        return dict(self.display)

    async def navigate(self, url: str) -> None:
        target = validate_http_url(url)
        page = await self._require_page()
        try:
            await page.goto(target, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            raise BrowserError(f"Navigation to {target} failed: {exc}") from exc
        await self._apply_zoom(page)
        await self.refresh_page_meta()

    async def reload(self) -> None:
        page = await self._require_page()
        try:
            await page.reload(wait_until="domcontentloaded", timeout=20000)
        except Exception as exc:
            raise BrowserError(f"Page reload failed: {exc}") from exc
        await self._apply_zoom(page)
        await self.refresh_page_meta()

    async def go_back(self) -> None:
        page = await self._require_page()
        try:
            resp = await page.go_back(wait_until="domcontentloaded", timeout=15000)
            if resp is None and self._context is not None:
                open_pages = [p for p in self._context.pages if not p.is_closed()]
                if len(open_pages) > 1:
                    await page.close()
                    remaining = [p for p in self._context.pages if not p.is_closed()]
                    if remaining:
                        self._page = remaining[-1]
                        page = self._page
        except Exception as exc:
            logger.debug("go_back returned cleanly after warning: %s", exc)
        await self._apply_zoom(page)
        await self.refresh_page_meta()

    async def go_forward(self) -> None:
        page = await self._require_page()
        try:
            await page.go_forward(wait_until="domcontentloaded", timeout=15000)
        except Exception as exc:
            logger.debug("go_forward returned cleanly after warning: %s", exc)
        await self._apply_zoom(page)
        await self.refresh_page_meta()

    async def _is_editable_focused(self, page: Any) -> bool:
        try:
            return bool(
                await page.evaluate(
                    "() => { const el = document.activeElement; if (!el) return false; "
                    "const tag = (el.tagName || '').toLowerCase(); "
                    "return tag === 'input' || tag === 'textarea' || !!el.isContentEditable; }"
                )
            )
        except Exception:
            return False

    async def send_input(self, payload: dict[str, Any]) -> None:
        input_type = payload.get("type")
        if input_type == "tap":
            x = int(payload["x"])
            y = int(payload["y"])
            page = await self._require_page()
            try:
                await page.mouse.click(x, y)
            except Exception as exc:
                raise BrowserError(f"Mouse click failed: {exc}") from exc
            await self.refresh_page_meta()
            return

        if input_type == "swipe":
            x1 = int(payload["x1"])
            y1 = int(payload["y1"])
            x2 = int(payload["x2"])
            y2 = int(payload["y2"])
            dur = clamp_int(int(payload.get("durationMs", 250)), 10, 5000)
            dx = x2 - x1
            dy = y2 - y1
            page = await self._require_page()
            try:
                if abs(dy) >= abs(dx) and abs(dy) > 10:
                    # Vertical swipe -> smooth mouse wheel scroll (finger up = scroll down).
                    await page.mouse.move(x1, y1)
                    steps = clamp_int(dur // 40, 3, 12)
                    step_dy = -float(dy) / steps
                    for _ in range(steps):
                        await page.mouse.wheel(0, step_dy)
                        await asyncio.sleep(0.015)
                elif abs(dx) >= 60 and abs(dx) > abs(dy) and not await self._is_editable_focused(page):
                    # Horizontal reader page swipe -> clean keyboard page turn.
                    await page.keyboard.press("ArrowRight" if dx < 0 else "ArrowLeft")
                else:
                    steps = clamp_int(dur // 20, 4, 25)
                    await page.mouse.move(x1, y1)
                    await page.mouse.down()
                    await page.mouse.move(x2, y2, steps=steps)
                    await page.mouse.up()
            except Exception as exc:
                raise BrowserError(f"Swipe input failed: {exc}") from exc
            await self.refresh_page_meta()
            return

        if input_type == "key":
            raw_key = payload.get("key")
            raw_code = payload.get("keycode")
            if raw_key is not None and str(raw_key).strip():
                key_name = str(raw_key).strip()
                if not KEY_NAME_RE.fullmatch(key_name):
                    raise ValueError(f"Invalid key name: {key_name}")
                page = await self._require_page()
                try:
                    await page.keyboard.press(key_name)
                except Exception as exc:
                    raise BrowserError(f"Key press failed: {exc}") from exc
                await self.refresh_page_meta()
                return

            if raw_code is None:
                raise ValueError("Missing keycode or key")

            if isinstance(raw_code, str) and not raw_code.strip().isdigit():
                key_name = raw_code.strip()
                if not KEY_NAME_RE.fullmatch(key_name):
                    raise ValueError(f"Invalid key name: {key_name}")
                page = await self._require_page()
                try:
                    await page.keyboard.press(key_name)
                except Exception as exc:
                    raise BrowserError(f"Key press failed: {exc}") from exc
                await self.refresh_page_meta()
                return

            keycode = clamp_int(int(raw_code), 0, 1000)
            if keycode == 4:
                await self.go_back()
                return
            if keycode == 3:
                default_url = self.sites[0]["url"] if self.sites else self.start_url
                if self.cached_url().rstrip("/") == default_url.rstrip("/"):
                    await self.reload()
                else:
                    await self.navigate(default_url)
                return
            if keycode == 135:
                await self.reload()
                return
            mapped = ANDROID_KEYCODE_TO_PLAYWRIGHT.get(keycode)
            if mapped is None:
                raise ValueError(f"Unsupported keycode: {keycode}")
            page = await self._require_page()
            try:
                await page.keyboard.press(mapped)
            except Exception as exc:
                raise BrowserError(f"Key press failed: {exc}") from exc
            await self.refresh_page_meta()
            return

        if input_type == "text":
            text = str(payload.get("text", ""))
            if not text:
                return
            page = await self._require_page()
            try:
                await page.keyboard.type(text, delay=10)
            except Exception as exc:
                raise BrowserError(f"Text typing failed: {exc}") from exc
            return

        if input_type == "launch":
            target = str(
                payload.get("package") or payload.get("url") or payload.get("site") or ""
            ).strip()
            url = self.resolve_launch_target(target)
            await self.navigate(url)
            return

        if input_type == "navigate":
            url = str(payload.get("url", "")).strip()
            await self.navigate(url)
            return

        if input_type == "reload":
            await self.reload()
            return

        if input_type == "back":
            await self.go_back()
            return

        if input_type == "forward":
            await self.go_forward()
            return

        raise ValueError(f"Unsupported input type: {input_type}")


# ---------------------------------------------------------------------------
# Capture Job Manager (supports BCE1 E2E encrypted capture + legacy unencrypted)
# ---------------------------------------------------------------------------

class CaptureManager:
    def __init__(self, browser: BrowserManager, cache_dir: Path) -> None:
        self.browser = browser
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
        turn_method: TurnMethod,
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

            if not await self.browser.ensure_ready():
                raise HTTPException(status_code=503, detail="Chromium browser is not ready")

            display = dict(self.browser.display)
            png_bytes = await self.browser.screenshot_png()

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
            if not await self.browser.ensure_ready():
                raise HTTPException(status_code=503, detail="Chromium browser is not ready")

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
        method = manifest.get("turnMethod", "arrow_right")
        if method in ("arrow_right", "volume_down"):
            await self.browser.send_input({"type": "key", "keycode": 25})
        else:
            width = int(manifest.get("width", DEFAULT_WIDTH))
            height = int(manifest.get("height", DEFAULT_HEIGHT))
            tap_x = max(1, int(width * 0.92))
            tap_y = max(1, int(height * 0.50))
            await self.browser.send_input({"type": "tap", "x": tap_x, "y": tap_y})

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

                png_bytes = await self.browser.screenshot_png()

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
    type: Literal[
        "tap",
        "swipe",
        "key",
        "text",
        "launch",
        "navigate",
        "reload",
        "back",
        "forward",
    ]
    x: Optional[int] = None
    y: Optional[int] = None
    x1: Optional[int] = None
    y1: Optional[int] = None
    x2: Optional[int] = None
    y2: Optional[int] = None
    durationMs: int = 250
    keycode: Optional[int | str] = None
    key: Optional[str] = None
    text: Optional[str] = None
    package: Optional[str] = None
    url: Optional[str] = None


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
    turnMethod: TurnMethod = "arrow_right"
    renderMode: RenderMode = "text"
    recipientPubKey: Optional[str] = None


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

browser_manager = BrowserManager(PROFILE_DIR)
capture_manager = CaptureManager(browser_manager, CACHE_DIR)
_startup_task: Optional[asyncio.Task[None]] = None


async def _browser_startup_loop() -> None:
    while True:
        try:
            if not browser_manager.ready:
                await browser_manager.ensure_ready()
        except Exception as exc:
            logger.debug("Browser startup loop error: %s", exc)
        await asyncio.sleep(15.0 if browser_manager.ready else 3.0)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _startup_task
    capture_manager.ensure_cache_dir()
    capture_manager.normalize_stale_jobs()
    _startup_task = asyncio.create_task(_browser_startup_loop())
    logger.info(
        "carrelcast started (backend=chromium, profile=%s, cache=%s, auth=%s)",
        PROFILE_DIR,
        CACHE_DIR,
        "enabled" if REMOTE_READER_TOKEN else "disabled",
    )
    try:
        yield
    finally:
        if _startup_task is not None:
            _startup_task.cancel()
            try:
                await _startup_task
            except asyncio.CancelledError:
                pass
        await capture_manager.stop_active()
        await browser_manager.close()


app = FastAPI(title="CarrelCast", version="3.0.0", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    ready = bool(browser_manager.ready)
    return {
        "ok": True,
        "service": "carrelcast",
        "backend": "chromium",
        "adbConnected": ready,
        "browserReady": ready,
        "mode": capture_manager.mode,
        "display": dict(browser_manager.display),
        "currentUrl": browser_manager.cached_url(),
        "pageTitle": browser_manager.page_title,
        "activeCapture": capture_manager.get_active_capture_summary(),
    }


@app.get("/api/status", dependencies=[Depends(require_auth)])
async def api_status() -> dict[str, Any]:
    ready = await browser_manager.ensure_ready()
    current_url, page_title = await browser_manager.refresh_page_meta()
    sites = browser_manager.get_sites()
    return {
        "ok": True,
        "service": "carrelcast",
        "backend": "chromium",
        "adbConnected": ready,
        "browserReady": ready,
        "mode": capture_manager.mode,
        "display": dict(browser_manager.display),
        "currentUrl": current_url,
        "pageTitle": page_title,
        "sites": sites,
        "apps": browser_manager.get_apps(),
        "activeCapture": capture_manager.get_active_capture_summary(),
        "jobs": capture_manager.list_jobs(),
    }


@app.get("/api/frame.png", dependencies=[Depends(require_auth)])
async def api_frame_png(
    preview1bit: int = Query(default=0, ge=0, le=1),
    renderMode: RenderMode = Query(default="text"),
) -> Response:
    try:
        png_bytes = await browser_manager.screenshot_png()
    except BrowserError as exc:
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
        await browser_manager.send_input(payload)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except BrowserError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {
        "ok": True,
        "type": req.type,
        "currentUrl": browser_manager.cached_url(),
        "pageTitle": browser_manager.page_title,
    }


@app.post("/api/display/text-size", dependencies=[Depends(require_auth)])
async def api_display_text_size(req: TextSizeRequest) -> dict[str, Any]:
    try:
        display = await browser_manager.set_text_size(
            font_scale=req.fontScale,
            dpi=req.dpi,
            action=req.action,
        )
    except BrowserError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"ok": True, "display": display}


@app.post("/api/display/profile", dependencies=[Depends(require_auth)])
async def api_display_profile(req: DisplayProfileRequest) -> dict[str, Any]:
    try:
        display = await browser_manager.set_display_profile(req.width, req.height, req.dpi)
    except BrowserError as exc:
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
    except BrowserError as exc:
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
                if stream_opts["preview1bit"]:
                    png_bytes = await browser_manager.screenshot_png(timeout=6.0)
                    payload = await asyncio.to_thread(
                        png_to_1bit_png, png_bytes, stream_opts["renderMode"]
                    )
                elif stream_opts["format"] == "png":
                    payload = await browser_manager.screenshot_png(timeout=6.0)
                else:
                    payload = await browser_manager.screenshot_jpeg(
                        quality=int(stream_opts["quality"]),
                        timeout=6.0,
                    )
                await websocket.send_bytes(payload)
            except BrowserError as exc:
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
                await browser_manager.send_input(msg)
            except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                await websocket.send_json({"type": "error", "detail": str(exc)})
            except BrowserError as exc:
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
