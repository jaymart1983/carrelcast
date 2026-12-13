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
DEFAULT_FONT_SCALE = round(max(0.70, min(2.00, float(os.getenv("DEFAULT_FONT_SCALE", "1.0")))), 2)
# Kindle Cloud Reader drops out of discrete paginated mode into continuous vertical scroll
# (and ignores ArrowLeft/ArrowRight) whenever CSS viewport width falls below ~360px.
MIN_KINDLE_PAGINATED_CSS_WIDTH = 372
MAX_EPUB_UPLOAD_BYTES = int(os.getenv("MAX_EPUB_UPLOAD_BYTES", str(100 * 1024 * 1024)))
DEFAULT_USER_AGENT = os.getenv(
    "BROWSER_USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
).strip()
START_URL = os.getenv("START_URL", "").strip()
CATALOG_PREPARE_SETTLE_S = float(os.getenv("CATALOG_PREPARE_SETTLE_S", "2.0"))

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
BOOK_ID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")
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
})();
"""

_CLEAN_READER_JS = """
() => {
  const STYLE_ID = '__carrelcast_clean_reader';
  const href = window.location.href || '';
  const host = (window.location.hostname || '').toLowerCase();
  const path = (window.location.pathname || '').toLowerCase();
  const search = (window.location.search || '').toLowerCase();
  const isKindleBook =
    host.includes('read.amazon.com') &&
    !path.includes('/kindle-library') &&
    !path.includes('/ap/signin') &&
    !path.includes('/signin') &&
    (search.includes('asin=') || path.includes('/reader') || path === '/' || path === '');

  const existing = document.getElementById(STYLE_ID);
  if (!isKindleBook) {
    if (existing) existing.remove();
    return { isBook: false, chromeVisible: false };
  }

  // Detect whether Kindle's floating toolbar / scrubber is currently shown.
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') < 0.05) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
  };
  let chromeVisible = false;
  const buttons = document.querySelectorAll('button, [role="button"], [role="slider"], header, nav');
  for (const el of buttons) {
    const label = ((el.getAttribute('aria-label') || '') + ' ' + (el.textContent || '')).toLowerCase();
    if (
      (label.includes('kindle library') ||
        label.includes('display settings') ||
        label.includes('font') ||
        label.includes('bookmark') ||
        label.includes('search') ||
        el.getAttribute('role') === 'slider') &&
      isVisible(el)
    ) {
      chromeVisible = true;
      break;
    }
  }

  if (!existing) {
    const style = document.createElement('style');
    style.id = STYLE_ID;
    style.textContent = `
      /* Hide Kindle Cloud Reader chrome overlays (toolbar, scrubber, bookmark ribbon, hover arrows) */
      header,
      footer,
      nav,
      [role="banner"],
      [role="navigation"],
      [role="contentinfo"],
      [role="slider"],
      [id*="top-menu"],
      [id*="bottom-menu"],
      [id*="reader-header"],
      [id*="reader-footer"],
      [id*="scrubber"],
      [id*="chevron"],
      [id*="bookmark"],
      [class*="top-chrome"],
      [class*="bottom-chrome"],
      [class*="TopChrome"],
      [class*="BottomChrome"],
      [class*="kr-header"],
      [class*="kr-footer"],
      [class*="scrubber"],
      [class*="Scrubber"],
      [class*="chevron"],
      [class*="Chevron"],
      [class*="page-turn"],
      [class*="PageTurn"],
      [class*="bookmark"],
      [class*="Bookmark"],
      button[aria-label*="Kindle Library" i],
      button[aria-label*="Previous" i],
      button[aria-label*="Next" i],
      button[aria-label*="Bookmark" i],
      button[aria-label*="Search" i],
      button[aria-label*="Display" i],
      button[aria-label*="Full screen" i],
      button[aria-label*="Fullscreen" i],
      ion-header,
      ion-footer,
      ion-toolbar {
        opacity: 0 !important;
        visibility: hidden !important;
        pointer-events: none !important;
      }
    `;
    (document.head || document.documentElement).appendChild(style);
  }

  // Auto-dismiss Kindle's "Most Recent Page Read" / Whispersync modal by clicking "No"
  // so it never blocks reading or gets burned into captured .bce pages.
  const dismissSyncDialog = () => {
    try {
      const candidates = document.querySelectorAll(
        '[role="dialog"], [role="alertdialog"], .a-popover-modal, .a-modal-scroller, ion-modal, div'
      );
      for (const el of candidates) {
        if (!isVisible(el)) continue;
        const txt = (el.innerText || el.textContent || '').toLowerCase();
        if (
          txt.length > 10 &&
          txt.length < 400 &&
          (txt.includes('most recent page') ||
            txt.includes('furthest page') ||
            txt.includes('last page read'))
        ) {
          const btns = el.querySelectorAll('button, [role="button"], input[type="button"]');
          for (const btn of btns) {
            const label = (btn.innerText || btn.textContent || btn.getAttribute('aria-label') || '')
              .trim()
              .toLowerCase();
            if (label === 'no' || label === 'cancel' || label === 'stay') {
              btn.click();
              return true;
            }
          }
        }
      }
    } catch (_) {}
    return false;
  };

  const dismissedSyncDialog = dismissSyncDialog();
  if (!window.__carrelcastSyncObserver && document.body && typeof MutationObserver !== 'undefined') {
    const obs = new MutationObserver(() => {
      dismissSyncDialog();
    });
    obs.observe(document.body, { childList: true, subtree: true });
    window.__carrelcastSyncObserver = obs;
  }

  return { isBook: true, chromeVisible, dismissedSyncDialog };
}
"""

_SYNC_KINDLE_FONT_JS = """
(extraScale) => {
  try {
    const host = (window.location.hostname || '').toLowerCase();
    if (!host.includes('read.amazon.')) return { changed: false };
    const raw = window.localStorage.getItem('TKWR_Display_Settings');
    if (!raw) return { changed: false };
    const cfg = JSON.parse(raw);
    if (!cfg || typeof cfg !== 'object') return { changed: false };
    const basePx = 19.8;
    const baseIdx = 5;
    const clampedExtra = Math.max(1.0, Math.min(2.0, Number(extraScale) || 1.0));
    const targetPx = Math.round(basePx * clampedExtra * 10) / 10;
    const targetIdx = Math.max(1, Math.min(11, Math.round(baseIdx + (clampedExtra - 1.0) * 10)));
    const prevPx = Number(cfg.fontSize || 0);
    const prevIdx = Number(cfg.fontSizeIndex || 0);
    let changed = false;
    if (Math.abs(prevPx - targetPx) >= 0.4 || prevIdx !== targetIdx) {
      cfg.fontSize = targetPx;
      cfg.fontSizeIndex = targetIdx;
      changed = true;
    }
    if (cfg.sideMargins !== 'narrow') {
      cfg.sideMargins = 'narrow';
      changed = true;
    }
    if (cfg.maxNumberColumns !== 1) {
      cfg.maxNumberColumns = 1;
      changed = true;
    }
    if (changed) {
      window.localStorage.setItem('TKWR_Display_Settings', JSON.stringify(cfg));
    }
    return { changed, targetPx, targetIdx };
  } catch (_) {
    return { changed: false };
  }
}
"""

_CATALOG_SCRAPE_JS = """
() => {
  const href = window.location.href || '';
  const host = (window.location.hostname || '').toLowerCase();
  const path = (window.location.pathname || '').toLowerCase();
  const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const isHttp = (u) => typeof u === 'string' && /^https?:\\/\\//i.test(u);
  const absUrl = (u) => {
    if (!u) return null;
    try {
      const resolved = new URL(u, href).href;
      return isHttp(resolved) ? resolved : null;
    } catch (_) {
      return null;
    }
  };

  if (host.includes('read.amazon.com')) {
    if (path.includes('/ap/signin') || path.includes('/signin')) {
      return { site: 'kindle', url: href, books: [] };
    }
    const byAsin = new Map();
    const asinRe = /^[A-Z0-9]{10}$/;
    const extractAsin = (el) => {
      const da = (el.getAttribute && (el.getAttribute('data-asin') || el.getAttribute('asin'))) || '';
      if (asinRe.test(da.toUpperCase())) return da.toUpperCase();
      const id = (el.id || '');
      let m = id.match(/(?:library-item-option-|title-|author-|cover-|book-)([A-Z0-9]{10})/i);
      if (m) return m[1].toUpperCase();
      const link = el.getAttribute && el.getAttribute('href');
      if (link) {
        m = link.match(/[?&]asin=([A-Z0-9]{10})/i);
        if (m) return m[1].toUpperCase();
      }
      return '';
    };

    const candidates = document.querySelectorAll(
      '[data-asin], [id^="library-item-option-"], [id^="title-"], [id^="cover-"], a[href*="asin="]'
    );
    for (const el of candidates) {
      const asin = extractAsin(el);
      if (!asin || byAsin.has(asin)) continue;
      const card =
        el.closest('[data-asin], li[id^="library-item-option-"], [role="listitem"], article, li') || el;
      const titleEl =
        document.getElementById(`title-${asin}`) ||
        card.querySelector('[data-testid*="title"], [class*="title"], h1, h2, h3, h4');
      const authorEl =
        document.getElementById(`author-${asin}`) ||
        card.querySelector('[data-testid*="author"], [class*="author"]');
      const coverEl =
        document.getElementById(`cover-${asin}`) ||
        card.querySelector('img');
      const img = coverEl && coverEl.tagName === 'IMG' ? coverEl : (coverEl ? coverEl.querySelector('img') : null);
      const coverUrl = img ? absUrl(img.currentSrc || img.src || img.getAttribute('data-src')) : null;
      let title = clean(titleEl ? titleEl.textContent : '');
      if (!title && img && img.alt) title = clean(img.alt);
      if (!title && card.getAttribute) title = clean(card.getAttribute('aria-label') || '');
      let author = clean(authorEl ? authorEl.textContent : '');
      if (!title) {
        const lines = (card.innerText || '').split(/\\n+/).map(clean).filter(Boolean);
        if (lines.length) title = lines[0];
        if (!author && lines.length > 1) author = lines[1];
      }
      if (!title) continue;
      byAsin.set(asin, {
        id: `kindle:${asin}`,
        site: 'kindle',
        title: title.slice(0, 200),
        author: author.slice(0, 160),
        coverUrl,
        openUrl: `https://read.amazon.com/?asin=${asin}`,
      });
    }

    if (byAsin.size > 0) {
      return { site: 'kindle', url: href, books: Array.from(byAsin.values()) };
    }

    // Fallback: visible book cards without explicit ASIN attributes
    const fallback = [];
    const seenTitles = new Set();
    const tiles = document.querySelectorAll('[role="listitem"], [class*="library-item"], [class*="book_item"]');
    for (const tile of tiles) {
      const img = tile.querySelector('img');
      const titleEl = tile.querySelector('[class*="title"], h2, h3');
      const authorEl = tile.querySelector('[class*="author"]');
      const title = clean((titleEl && titleEl.textContent) || (img && img.alt) || '');
      if (!title || seenTitles.has(title.toLowerCase())) continue;
      seenTitles.add(title.toLowerCase());
      const author = clean(authorEl ? authorEl.textContent : '');
      const coverUrl = img ? absUrl(img.currentSrc || img.src) : null;
      fallback.push({
        id: '',
        site: 'kindle',
        title: title.slice(0, 200),
        author: author.slice(0, 160),
        coverUrl,
        openUrl: 'https://read.amazon.com/kindle-library',
      });
    }
    return { site: 'kindle', url: href, books: fallback };
  }

  if (host.includes('libbyapp.com')) {
    const books = [];
    const seen = new Set();
    const tiles = document.querySelectorAll(
      '.title-tile, [class*="title-tile"], [class*="TitleTile"], [data-test-id*="title"], article, li'
    );
    for (const tile of tiles) {
      const titleEl = tile.querySelector('.title-tile-title, [class*="title-tile-title"], [class*="Title"], h2, h3');
      const authorEl = tile.querySelector('.title-tile-author, [class*="title-tile-author"], [class*="Author"], [class*="author"]');
      const img = tile.querySelector('img');
      const link = tile.querySelector('a[href]');
      const title = clean((titleEl && titleEl.textContent) || (img && img.alt) || '');
      if (!title || title.length < 2) continue;
      if (!img && !titleEl) continue;
      const author = clean(authorEl ? authorEl.textContent : '');
      const key = `${title.toLowerCase()}|${author.toLowerCase()}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const coverUrl = img ? absUrl(img.currentSrc || img.src) : null;
      const openUrl = (link && absUrl(link.getAttribute('href'))) || 'https://libbyapp.com/shelf';
      books.push({
        id: '',
        site: 'libby',
        title: title.slice(0, 200),
        author: author.slice(0, 160),
        coverUrl,
        openUrl,
      });
    }
    return { site: 'libby', url: href, books };
  }

  return { site: null, url: href, books: [] };
}
"""

_NON_TEXT_INPUT_TYPES: frozenset[str] = frozenset(
    {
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
    }
)

_ALLOWED_INPUT_TYPES: frozenset[str] = frozenset(
    {
        "email",
        "password",
        "search",
        "tel",
        "number",
        "url",
        "text",
    }
)

_FOCUSED_INPUT_JS = """
(requireFocus) => {
  const NON_TEXT = new Set([
    'button', 'submit', 'reset', 'checkbox', 'radio',
    'hidden', 'range', 'file', 'image', 'color'
  ]);
  const ALLOWED = new Set([
    'email', 'password', 'search', 'tel', 'number', 'url', 'text'
  ]);
  const INPUTMODE_MAP = {
    email: 'email',
    tel: 'tel',
    url: 'url',
    search: 'search',
    numeric: 'number',
    decimal: 'number',
  };
  if (requireFocus && typeof document.hasFocus === 'function' && !document.hasFocus()) {
    return { focused: false, inputType: 'text', placeholder: '' };
  }
  let doc = document;
  let el = doc ? doc.activeElement : null;
  let depth = 0;
  while (el && depth < 10) {
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'iframe' || tag === 'frame') {
      try {
        const childDoc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
        if (!childDoc || childDoc === doc) {
          return { focused: false, inputType: 'text', placeholder: '', crossOriginFrame: true };
        }
        doc = childDoc;
        el = doc.activeElement;
        depth += 1;
        continue;
      } catch (_) {
        return { focused: false, inputType: 'text', placeholder: '', crossOriginFrame: true };
      }
    }
    if (el.shadowRoot && el.shadowRoot.activeElement && el.shadowRoot.activeElement !== el) {
      el = el.shadowRoot.activeElement;
      depth += 1;
      continue;
    }
    break;
  }
  if (!el) {
    return { focused: false, inputType: 'text', placeholder: '' };
  }
  const getAttr = (node, name) => (typeof node.getAttribute === 'function' ? (node.getAttribute(name) || '') : '');
  const tag = (el.tagName || '').toLowerCase();
  if (tag === 'input') {
    if (el.disabled || el.readOnly) {
      return { focused: false, inputType: 'text', placeholder: '' };
    }
    const rawType = String(getAttr(el, 'type') || el.type || 'text').toLowerCase().trim() || 'text';
    if (NON_TEXT.has(rawType)) {
      return { focused: false, inputType: 'text', placeholder: '' };
    }
    let inputType = ALLOWED.has(rawType) ? rawType : 'text';
    if (inputType === 'text') {
      const mode = String(getAttr(el, 'inputmode') || el.inputMode || '').toLowerCase().trim();
      if (INPUTMODE_MAP[mode]) {
        inputType = INPUTMODE_MAP[mode];
      }
    }
    const placeholder = String(getAttr(el, 'placeholder') || getAttr(el, 'aria-label') || '')
      .replace(/\\s+/g, ' ')
      .trim()
      .slice(0, 120);
    return { focused: true, inputType, placeholder };
  }
  if (tag === 'textarea') {
    if (el.disabled || el.readOnly) {
      return { focused: false, inputType: 'text', placeholder: '' };
    }
    const placeholder = String(getAttr(el, 'placeholder') || getAttr(el, 'aria-label') || '')
      .replace(/\\s+/g, ' ')
      .trim()
      .slice(0, 120);
    return { focused: true, inputType: 'text', placeholder };
  }
  if (el.isContentEditable) {
    const placeholder = String(
      getAttr(el, 'placeholder') || getAttr(el, 'data-placeholder') || getAttr(el, 'aria-label') || ''
    )
      .replace(/\\s+/g, ' ')
      .trim()
      .slice(0, 120);
    return { focused: true, inputType: 'text', placeholder };
  }
  return { focused: false, inputType: 'text', placeholder: '' };
}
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


def normalize_frame_size(
    image_bytes: bytes,
    target_width: int,
    target_height: int,
    *,
    fmt: Literal["PNG", "JPEG"],
    quality: int = 75,
) -> bytes:
    """Ensure captured frames match exact target physical reader pixels."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        if img.size == (target_width, target_height):
            return image_bytes
        resized = img.convert("RGB").resize(
            (target_width, target_height), Image.Resampling.LANCZOS
        )
        buf = io.BytesIO()
        if fmt == "JPEG":
            resized.save(buf, format="JPEG", quality=clamp_int(quality, 20, 95), optimize=True)
        else:
            resized.save(buf, format="PNG")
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
            "fontScale": DEFAULT_FONT_SCALE,
        }
        self.current_url: str = ""
        self.page_title: str = ""
        self._lifecycle_lock = asyncio.Lock()
        self._playwright: Any = None
        self._context: Any = None
        self._page: Any = None
        self._cdp_sessions: dict[int, Any] = {}

    @property
    def effective_zoom(self) -> float:
        scale = float(self.display.get("fontScale", 1.0))
        dpi = int(self.display.get("dpi", DEFAULT_DPI))
        return round(max(0.5, min(3.0, scale * (dpi / float(DEFAULT_DPI)))), 3)

    @staticmethod
    def _is_kindle_url(url: Optional[str]) -> bool:
        host = (urlparse((url or "").strip()).hostname or "").lower()
        return "read.amazon." in host

    @staticmethod
    def _is_kindle_book_url(url: Optional[str]) -> bool:
        parsed = urlparse((url or "").strip())
        host = (parsed.hostname or "").lower()
        if "read.amazon." not in host:
            return False
        path = (parsed.path or "").lower()
        query = (parsed.query or "").lower()
        if "/kindle-library" in path or "/ap/signin" in path or "/signin" in path:
            return False
        return "asin=" in query or "/reader" in path

    def viewport_layout(
        self, url: Optional[str] = None
    ) -> tuple[int, int, float, Optional[dict[str, int]]]:
        """Compute Chromium CSS viewport (vp_w, vp_h), deviceScaleFactor, and optional
        screenshot clip rect `{x, y, width, height}`.

        On open Kindle Cloud Reader book pages (`read.amazon.*/?asin=...`), Kindle reserves
        large desktop gutters (~20px + 10% width on left/right, ~68px top, ~96px bottom) even
        in narrow-margin mode. Overscanning the viewport by the dead outer gutter and clipping
        to the inner text box yields crisp ~15px e-ink margins at 1:1 physical pixels while
        keeping `vp_w >= MIN_KINDLE_PAGINATED_CSS_WIDTH` so Kindle stays strictly paginated.
        """
        phys_w = clamp_int(int(self.display.get("width", DEFAULT_WIDTH)), 240, 2560)
        phys_h = clamp_int(int(self.display.get("height", DEFAULT_HEIGHT)), 240, 2560)
        scale = self.effective_zoom
        active_url = url if url is not None else (self.cached_url() or self.start_url)

        if self._is_kindle_book_url(active_url):
            # Target logical CSS size of the cropped frame that maps 1:1 to (phys_w, phys_h).
            target_css_w = phys_w if abs(scale - 1.0) < 0.005 else max(240, int(round(phys_w / scale)))
            effective_scale = phys_w / float(target_css_w)
            target_css_h = max(240, int(round(phys_h / effective_scale)))
            dpr = round(effective_scale, 6)

            # Kindle horizontal gutter = 20 + 0.10 * vp_w; keep ~12px CSS visible margin each side.
            vp_css_w = max(
                min(phys_w, MIN_KINDLE_PAGINATED_CSS_WIDTH),
                int(round((target_css_w + 16) / 0.80)),
            )
            crop_x = max(0, (vp_css_w - target_css_w) // 2)
            # Kindle vertical gutters = ~68px top, ~96px bottom; trim 54px top + 82px bottom.
            crop_y = 54
            vp_css_h = target_css_h + 136
            clip = {
                "x": crop_x,
                "y": crop_y,
                "width": target_css_w,
                "height": target_css_h,
            }
            return vp_css_w, vp_css_h, dpr, clip

        if abs(scale - 1.0) < 0.005:
            return phys_w, phys_h, 1.0, None
        min_css_w = min(phys_w, MIN_KINDLE_PAGINATED_CSS_WIDTH) if self._is_kindle_url(active_url) else 200
        css_w = max(min_css_w, int(round(phys_w / scale)))
        effective_scale = phys_w / float(css_w)
        css_h = max(240, int(round(phys_h / effective_scale)))
        dpr = round(effective_scale, 6)
        return css_w, css_h, dpr, None

    def css_viewport_metrics(self, url: Optional[str] = None) -> tuple[int, int, float]:
        vp_w, vp_h, dpr, _ = self.viewport_layout(url=url)
        return vp_w, vp_h, dpr

    def phys_to_css(self, x: float, y: float) -> tuple[int, int]:
        """Map physical frame coordinates (0..width, 0..height) to CSS viewport coordinates."""
        phys_w = max(1, int(self.display.get("width", DEFAULT_WIDTH)))
        phys_h = max(1, int(self.display.get("height", DEFAULT_HEIGHT)))
        vp_w, vp_h, _, clip = self.viewport_layout()
        if clip is not None:
            cx = clip["x"] + int(round(float(x) * clip["width"] / phys_w))
            cy = clip["y"] + int(round(float(y) * clip["height"] / phys_h))
            return max(0, min(vp_w - 1, cx)), max(0, min(vp_h - 1, cy))
        if vp_w == phys_w and vp_h == phys_h:
            return int(round(x)), int(round(y))
        cx = max(0, min(vp_w - 1, int(round(float(x) * vp_w / phys_w))))
        cy = max(0, min(vp_h - 1, int(round(float(y) * vp_h / phys_h))))
        return cx, cy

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

    def _attach_page_hooks(self, page: Any) -> None:
        if not hasattr(page, "on"):
            return
        page_key = id(page)

        def _on_close(*_args: Any) -> None:
            self._cdp_sessions.pop(page_key, None)

        try:
            page.on("close", _on_close)
        except Exception:
            pass

    def _on_new_page(self, page: Any) -> None:
        self._page = page
        self._attach_page_hooks(page)
        try:
            asyncio.get_running_loop().create_task(self._configure_new_page(page))
        except RuntimeError:
            pass

    async def _configure_new_page(self, page: Any) -> None:
        try:
            await self._apply_display_metrics(page)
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
            self._attach_page_hooks(self._page)
            await self._apply_display_metrics(self._page)
        return self._page

    async def _teardown_locked(self) -> None:
        self.ready = False
        self._page = None
        self._cdp_sessions.clear()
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
                css_w, css_h, dpr = self.css_viewport_metrics()
                self._context = await self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    headless=True,
                    viewport={
                        "width": css_w,
                        "height": css_h,
                    },
                    device_scale_factor=dpr,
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
                await self._context.add_init_script(_INIT_SCRIPT)
                self._context.on("page", self._on_new_page)

                if self._context.pages:
                    self._page = self._context.pages[0]
                else:
                    self._page = await self._context.new_page()

                self._attach_page_hooks(self._page)
                await self._apply_display_metrics(self._page)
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
                await self._apply_display_metrics(self._page)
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

    async def _get_cdp_session(self, page: Any) -> Any:
        key = id(page)
        cached = self._cdp_sessions.get(key)
        if cached is not None:
            return cached
        if self._context is None or not hasattr(self._context, "new_cdp_session"):
            return None
        try:
            cdp = await self._context.new_cdp_session(page)
            self._cdp_sessions[key] = cdp
            return cdp
        except Exception as exc:
            logger.debug("CDP session unavailable: %s", exc)
            return None

    async def _apply_display_metrics(self, page: Any) -> None:
        page_url = getattr(page, "url", None) or self.cached_url() or self.start_url
        css_w, css_h, dpr = self.css_viewport_metrics(url=page_url)
        try:
            await page.set_viewport_size({"width": css_w, "height": css_h})
        except Exception as exc:
            raise BrowserError(f"Viewport resize failed: {exc}") from exc

        cdp = await self._get_cdp_session(page)
        if cdp is not None:
            try:
                await cdp.send(
                    "Emulation.setDeviceMetricsOverride",
                    {
                        "width": css_w,
                        "height": css_h,
                        "deviceScaleFactor": dpr,
                        "mobile": False,
                        "screenWidth": css_w,
                        "screenHeight": css_h,
                    },
                )
            except Exception as exc:
                # Recreate CDP session once if target navigated/reattached
                self._cdp_sessions.pop(id(page), None)
                logger.debug("CDP setDeviceMetricsOverride retrying once: %s", exc)
                cdp = await self._get_cdp_session(page)
                if cdp is not None:
                    try:
                        await cdp.send(
                            "Emulation.setDeviceMetricsOverride",
                            {
                                "width": css_w,
                                "height": css_h,
                                "deviceScaleFactor": dpr,
                                "mobile": False,
                                "screenWidth": css_w,
                                "screenHeight": css_h,
                            },
                        )
                    except Exception as exc2:
                        logger.warning("CDP setDeviceMetricsOverride failed: %s", exc2)

        try:
            await page.evaluate(
                """() => {
                  try {
                    if (document.documentElement && document.documentElement.style.zoom) {
                      document.documentElement.style.zoom = '';
                    }
                    window.dispatchEvent(new Event('resize'));
                  } catch (_) {}
                }"""
            )
        except Exception as exc:
            logger.debug("Resize reflow event skipped: %s", exc)
        await self.apply_clean_reader_mode(page, dismiss_chrome=False)

    async def apply_clean_reader_mode(
        self,
        page: Any = None,
        *,
        dismiss_chrome: bool = False,
    ) -> bool:
        """Hide web reader chrome overlays (Kindle top bar, scrubber, bookmark ribbon, arrows)
        on open book pages without affecting library or sign-in screens."""
        try:
            target = page if page is not None else await self._require_page()
            res = await asyncio.wait_for(target.evaluate(_CLEAN_READER_JS), timeout=2.0)
            if isinstance(res, dict) and res.get("isBook"):
                if dismiss_chrome and res.get("chromeVisible"):
                    css_w, css_h, _ = self.css_viewport_metrics()
                    await target.mouse.click(css_w // 2, css_h // 2)
                    await asyncio.sleep(0.25)
                    await asyncio.wait_for(target.evaluate(_CLEAN_READER_JS), timeout=2.0)
                return True
        except Exception as exc:
            logger.debug("Clean reader mode skipped: %s", exc)
        return False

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
        page_url = getattr(page, "url", None) or self.cached_url() or self.start_url
        _, _, _, clip = self.viewport_layout(url=page_url)
        try:
            kwargs: dict[str, Any] = {"type": "png", "timeout": int(timeout * 1000)}
            if clip is not None:
                kwargs["clip"] = clip
            data = await page.screenshot(**kwargs)
        except Exception as exc:
            raise BrowserError(f"Browser PNG screenshot failed: {exc}") from exc
        if not data or not data.startswith(PNG_MAGIC):
            raise BrowserError("Browser screenshot returned invalid PNG data")
        phys_w = int(self.display["width"])
        phys_h = int(self.display["height"])
        return await asyncio.to_thread(
            normalize_frame_size, data, phys_w, phys_h, fmt="PNG"
        )

    async def screenshot_jpeg(self, quality: int = 75, timeout: float = 10.0) -> bytes:
        page = await self._require_page()
        q = clamp_int(quality, 20, 95)
        page_url = getattr(page, "url", None) or self.cached_url() or self.start_url
        _, _, _, clip = self.viewport_layout(url=page_url)
        try:
            kwargs: dict[str, Any] = {"type": "jpeg", "quality": q, "timeout": int(timeout * 1000)}
            if clip is not None:
                kwargs["clip"] = clip
            data = await page.screenshot(**kwargs)
        except Exception as exc:
            raise BrowserError(f"Browser JPEG screenshot failed: {exc}") from exc
        if not data:
            raise BrowserError("Browser screenshot returned empty JPEG data")
        phys_w = int(self.display["width"])
        phys_h = int(self.display["height"])
        return await asyncio.to_thread(
            normalize_frame_size, data, phys_w, phys_h, fmt="JPEG", quality=q
        )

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
            target_scale = DEFAULT_FONT_SCALE
            target_dpi = DEFAULT_DPI

        if font_scale is not None:
            target_scale = clamp_float(font_scale, 0.70, 2.00)
        if dpi is not None:
            target_dpi = clamp_int(dpi, 120, 480)

        self.display["fontScale"] = target_scale
        self.display["dpi"] = target_dpi

        page = await self._require_page()
        await self._apply_display_metrics(page)
        await self._sync_kindle_font_settings(page)
        return dict(self.display)

    async def _sync_kindle_font_settings(self, page: Any) -> None:
        """Apply any font scaling above the Kindle paginated CSS width floor via Kindle's
        native TKWR_Display_Settings so large font sizes still use discrete paginated mode."""
        page_url = getattr(page, "url", None) or self.cached_url() or ""
        if not self._is_kindle_url(page_url):
            return
        _, _, dpr = self.css_viewport_metrics(url=page_url)
        extra_scale = max(1.0, self.effective_zoom / max(0.5, dpr))
        try:
            res = await asyncio.wait_for(
                page.evaluate(_SYNC_KINDLE_FONT_JS, round(extra_scale, 3)),
                timeout=2.0,
            )
            if isinstance(res, dict) and res.get("changed"):
                await page.reload(wait_until="domcontentloaded", timeout=20000)
                await self._apply_display_metrics(page)
        except Exception as exc:
            logger.debug("Kindle native font sync skipped: %s", exc)

    async def set_display_profile(self, width: int, height: int, dpi: int) -> dict[str, Any]:
        w = clamp_int(width, 240, 2560)
        h = clamp_int(height, 240, 2560)
        d = clamp_int(dpi, 120, 640)
        self.display["width"] = w
        self.display["height"] = h
        self.display["dpi"] = d

        page = await self._require_page()
        await self._apply_display_metrics(page)
        return dict(self.display)

    async def navigate(self, url: str) -> None:
        target = validate_http_url(url)
        page = await self._require_page()
        try:
            await page.goto(target, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            raise BrowserError(f"Navigation to {target} failed: {exc}") from exc
        await self._apply_display_metrics(page)
        await self.refresh_page_meta()

    async def reload(self) -> None:
        page = await self._require_page()
        try:
            await page.reload(wait_until="domcontentloaded", timeout=20000)
        except Exception as exc:
            raise BrowserError(f"Page reload failed: {exc}") from exc
        await self._apply_display_metrics(page)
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
        await self._apply_display_metrics(page)
        await self.refresh_page_meta()

    async def go_forward(self) -> None:
        page = await self._require_page()
        try:
            await page.go_forward(wait_until="domcontentloaded", timeout=15000)
        except Exception as exc:
            logger.debug("go_forward returned cleanly after warning: %s", exc)
        await self._apply_display_metrics(page)
        await self.refresh_page_meta()

    @staticmethod
    def _normalize_focused_input_info(raw: Any) -> dict[str, Any]:
        unfocused: dict[str, Any] = {
            "type": "input_focus",
            "focused": False,
            "inputType": "text",
            "placeholder": "",
        }
        if not isinstance(raw, dict) or not raw.get("focused"):
            return unfocused
        raw_type = str(raw.get("inputType") or "text").strip().lower()
        if raw_type in _NON_TEXT_INPUT_TYPES:
            return unfocused
        input_type = raw_type if raw_type in _ALLOWED_INPUT_TYPES else "text"
        placeholder = str(raw.get("placeholder") or "").strip()[:120]
        return {
            "type": "input_focus",
            "focused": True,
            "inputType": input_type,
            "placeholder": placeholder,
        }

    async def get_focused_input_info(self, page: Any = None) -> dict[str, Any]:
        unfocused: dict[str, Any] = {
            "type": "input_focus",
            "focused": False,
            "inputType": "text",
            "placeholder": "",
        }
        try:
            target_page = page
            if target_page is None:
                if not self.ready or self._context is None:
                    return unfocused
                target_page = await self._ensure_active_page()
            raw = await asyncio.wait_for(
                target_page.evaluate(_FOCUSED_INPUT_JS, False),
                timeout=1.5,
            )
            if isinstance(raw, dict) and raw.get("crossOriginFrame"):
                main_frame = getattr(target_page, "main_frame", None)
                for frame in getattr(target_page, "frames", []) or []:
                    if frame is main_frame:
                        continue
                    try:
                        child_raw = await asyncio.wait_for(
                            frame.evaluate(_FOCUSED_INPUT_JS, True),
                            timeout=0.5,
                        )
                    except Exception:
                        continue
                    child_info = self._normalize_focused_input_info(child_raw)
                    if child_info["focused"]:
                        return child_info
                return unfocused
            return self._normalize_focused_input_info(raw)
        except Exception as exc:
            logger.debug("Focused input inspection skipped: %s", exc)
            return unfocused

    async def _is_editable_focused(self, page: Any) -> bool:
        info = await self.get_focused_input_info(page)
        return bool(info.get("focused", False))

    async def send_input(self, payload: dict[str, Any]) -> None:
        input_type = payload.get("type")
        if input_type == "tap":
            x = int(payload["x"])
            y = int(payload["y"])
            cx, cy = self.phys_to_css(x, y)
            page = await self._require_page()
            try:
                await page.mouse.click(cx, cy)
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
            cx1, cy1 = self.phys_to_css(x1, y1)
            cx2, cy2 = self.phys_to_css(x2, y2)
            css_dy = cy2 - cy1
            page = await self._require_page()
            try:
                if abs(dy) >= abs(dx) and abs(dy) > 10:
                    # Vertical swipe -> smooth mouse wheel scroll (finger up = scroll down).
                    await page.mouse.move(cx1, cy1)
                    steps = clamp_int(dur // 40, 3, 12)
                    step_dy = -float(css_dy if css_dy != 0 else dy) / steps
                    for _ in range(steps):
                        await page.mouse.wheel(0, step_dy)
                        await asyncio.sleep(0.015)
                elif abs(dx) >= 60 and abs(dx) > abs(dy) and not await self._is_editable_focused(page):
                    # Horizontal reader page swipe -> clean keyboard page turn.
                    await page.keyboard.press("ArrowRight" if dx < 0 else "ArrowLeft")
                else:
                    steps = clamp_int(dur // 20, 4, 25)
                    await page.mouse.move(cx1, cy1)
                    await page.mouse.down()
                    await page.mouse.move(cx2, cy2, steps=steps)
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

    def detect_site(self, url: Optional[str] = None) -> Optional[str]:
        target_url = (url if url is not None else self.cached_url()).strip()
        if not target_url:
            return None
        host = (urlparse(target_url).hostname or "").lower()
        if not host:
            return None
        for site in self.sites:
            site_host = (urlparse(site["url"]).hostname or "").lower()
            if site_host and (host == site_host or host.endswith(f".{site_host}")):
                return site["id"]
        if "amazon.com" in host:
            return "kindle"
        if "libbyapp.com" in host or "overdrive.com" in host:
            return "libby"
        return host

    def get_site_turn_method(self, site_id: Optional[str]) -> TurnMethod:
        if site_id:
            lowered = site_id.lower()
            for site in self.sites:
                if site["id"].lower() == lowered:
                    tm = site.get("turnMethod", "arrow_right")
                    if tm in ("arrow_right", "volume_down", "tap_right"):
                        return tm  # type: ignore[return-value]
        return "arrow_right"

    async def scrape_catalog_items(self) -> tuple[Optional[str], list[dict[str, Any]]]:
        """Inspect the currently open DOM for reader library books without disrupting streams."""
        page = await self._require_page()
        await self.refresh_page_meta()
        try:
            raw = await page.evaluate(_CATALOG_SCRAPE_JS)
        except Exception as exc:
            raise BrowserError(f"Catalog DOM inspection failed: {exc}") from exc
        if not isinstance(raw, dict):
            return self.detect_site(), []
        site = raw.get("site") or self.detect_site(str(raw.get("url") or ""))
        raw_books = raw.get("books") if isinstance(raw.get("books"), list) else []
        cleaned: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in raw_books:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            author = str(item.get("author") or "").strip()
            item_site = str(item.get("site") or site or "web").strip().lower() or "web"
            raw_id = str(item.get("id") or "").strip()
            if raw_id and BOOK_ID_RE.fullmatch(raw_id):
                book_id = raw_id
            else:
                digest = hashlib.sha1(f"{item_site}|{title.lower()}|{author.lower()}".encode("utf-8")).hexdigest()[:12]
                book_id = f"{item_site}:{digest}"
            if book_id in seen_ids:
                continue
            seen_ids.add(book_id)
            cover_url = item.get("coverUrl")
            if isinstance(cover_url, str) and cover_url.strip():
                try:
                    cover_url = validate_http_url(cover_url)
                except ValueError:
                    cover_url = None
            else:
                cover_url = None
            open_url = item.get("openUrl")
            if isinstance(open_url, str) and open_url.strip():
                try:
                    open_url = validate_http_url(open_url)
                except ValueError:
                    open_url = None
            else:
                open_url = None
            cleaned.append(
                {
                    "id": book_id,
                    "site": item_site,
                    "title": title,
                    "author": author,
                    "coverUrl": cover_url,
                    "openUrl": open_url,
                }
            )
        return site, cleaned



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
        summary: dict[str, Any] = {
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
        if manifest.get("catalogBookId"):
            summary["catalogBookId"] = manifest["catalogBookId"]
        return summary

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

    def list_manifests(self) -> list[dict[str, Any]]:
        manifests: list[dict[str, Any]] = []
        if not self.cache_dir.is_dir():
            return manifests
        for entry in self.cache_dir.iterdir():
            if not entry.is_dir() or not JOB_ID_RE.fullmatch(entry.name):
                continue
            mpath = entry / "manifest.json"
            if not mpath.is_file():
                continue
            try:
                with mpath.open("r", encoding="utf-8") as fh:
                    manifests.append(json.load(fh))
            except Exception as exc:
                logger.warning("Skipping corrupt manifest %s: %s", mpath, exc)
        manifests.sort(key=lambda m: m.get("createdAt") or "", reverse=True)
        return manifests

    def list_jobs(self) -> list[dict[str, Any]]:
        return [self.summarize_manifest(m) for m in self.list_manifests()]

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
        catalog_book_id: Optional[str] = None,
        site: Optional[str] = None,
        open_url: Optional[str] = None,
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

            await self.browser.apply_clean_reader_mode(dismiss_chrome=True)
            display = dict(self.browser.display)
            png_bytes = await self.browser.screenshot_png()

            now = utc_now_iso()
            ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            job_id = f"{ts_slug}-{secrets.token_hex(3)}"
            job_title = (title or "").strip() or f"Capture {ts_slug}"
            job_author = (author or "").strip()
            single_page = max_pages == 1
            extra_meta: dict[str, Any] = {"cleanReader": True, "cleanReaderVersion": 2}
            if catalog_book_id:
                extra_meta["catalogBookId"] = catalog_book_id
            effective_site = site or self.browser.detect_site()
            if effective_site:
                extra_meta["site"] = effective_site
            effective_open_url = open_url or self.browser.cached_url() or None
            if effective_open_url:
                extra_meta["openUrl"] = effective_open_url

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
                    **extra_meta,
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
                **extra_meta,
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
# Catalog Manager (Store tab book discovery + one-tap prepare/capture)
# ---------------------------------------------------------------------------

class CatalogManager:
    def __init__(
        self,
        browser: BrowserManager,
        capture: CaptureManager,
        cache_dir: Path,
    ) -> None:
        self.browser = browser
        self.capture = capture
        self.cache_dir = cache_dir
        self._sync_lock = asyncio.Lock()
        self._last_opportunistic_ts: float = 0.0

    @property
    def catalog_path(self) -> Path:
        return self.cache_dir / "catalog.json"

    def _read_store(self) -> tuple[Optional[str], list[dict[str, Any]]]:
        path = self.catalog_path
        if not path.is_file():
            return None, []
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return None, []
            last_synced = data.get("lastSyncedAt")
            books = data.get("books")
            if not isinstance(books, list):
                books = []
            return (str(last_synced) if last_synced else None), [
                b for b in books if isinstance(b, dict) and b.get("id") and b.get("title")
            ]
        except Exception as exc:
            logger.warning("Failed reading catalog.json: %s", exc)
            return None, []

    def _write_store(self, last_synced_at: Optional[str], books: list[dict[str, Any]]) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path = self.catalog_path
        tmp = self.cache_dir / "catalog.json.tmp"
        payload = {
            "lastSyncedAt": last_synced_at,
            "books": books,
        }
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, path)

    @staticmethod
    def _job_rank(manifest: dict[str, Any]) -> tuple[int, int, str]:
        status = str(manifest.get("status", ""))
        is_capturing = 1 if status == "capturing" else 0
        is_complete = 1 if manifest.get("complete") else 0
        updated = str(manifest.get("updatedAt") or manifest.get("createdAt") or "")
        return (is_capturing, is_complete, updated)

    @staticmethod
    def _job_to_catalog_status(manifest: Optional[dict[str, Any]]) -> str:
        if not manifest:
            return "available"
        if manifest.get("status") == "capturing":
            return "capturing"
        pages = int(manifest.get("pagesCaptured", len(manifest.get("pages", []))))
        if pages > 0 and manifest.get("status") != "error":
            return "ready"
        return "available"

    def get_catalog(self) -> dict[str, Any]:
        last_synced_at, persisted_books = self._read_store()
        manifests = self.capture.list_manifests()

        by_book_id: dict[str, list[dict[str, Any]]] = {}
        by_title_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for m in manifests:
            cid = m.get("catalogBookId")
            if isinstance(cid, str) and cid.strip():
                by_book_id.setdefault(cid.strip(), []).append(m)
            tkey = (
                str(m.get("title") or "").strip().lower(),
                str(m.get("author") or "").strip().lower(),
            )
            if tkey[0]:
                by_title_key.setdefault(tkey, []).append(m)

        matched_job_ids: set[str] = set()
        merged_books: list[dict[str, Any]] = []

        for item in persisted_books:
            book_id = str(item["id"])
            title = str(item.get("title") or "").strip()
            author = str(item.get("author") or "").strip()
            candidates = list(by_book_id.get(book_id, []))
            if not candidates and title:
                candidates = [
                    m
                    for m in by_title_key.get((title.lower(), author.lower()), [])
                    if not m.get("catalogBookId")
                ]
            best_job: Optional[dict[str, Any]] = None
            if candidates:
                best_job = max(candidates, key=self._job_rank)
                matched_job_ids.add(str(best_job["jobId"]))

            pages_captured = (
                int(best_job.get("pagesCaptured", len(best_job.get("pages", []))))
                if best_job
                else 0
            )
            merged_books.append(
                {
                    "id": book_id,
                    "site": str(item.get("site") or "web"),
                    "title": title,
                    "author": author,
                    "coverUrl": item.get("coverUrl") or None,
                    "openUrl": item.get("openUrl") or None,
                    "status": self._job_to_catalog_status(best_job),
                    "jobId": str(best_job["jobId"]) if best_job else None,
                    "pagesCaptured": pages_captured,
                    "complete": bool(best_job.get("complete", False)) if best_job else False,
                    "encrypted": bool(best_job.get("encrypted", False)) if best_job else False,
                }
            )

        # Merge any capture jobs not already attached to a scraped catalog entry.
        seen_catalog_ids = {b["id"] for b in merged_books}
        for m in manifests:
            job_id = str(m["jobId"])
            if job_id in matched_job_ids:
                continue
            cid = str(m.get("catalogBookId") or "").strip()
            entry_id = cid if (cid and cid not in seen_catalog_ids) else f"job:{job_id}"
            seen_catalog_ids.add(entry_id)
            pages_captured = int(m.get("pagesCaptured", len(m.get("pages", []))))
            merged_books.append(
                {
                    "id": entry_id,
                    "site": str(m.get("site") or "capture"),
                    "title": str(m.get("title") or job_id),
                    "author": str(m.get("author") or ""),
                    "coverUrl": None,
                    "openUrl": m.get("openUrl") or None,
                    "status": self._job_to_catalog_status(m),
                    "jobId": job_id,
                    "pagesCaptured": pages_captured,
                    "complete": bool(m.get("complete", False)),
                    "encrypted": bool(m.get("encrypted", False)),
                }
            )

        return {
            "books": merged_books,
            "lastSyncedAt": last_synced_at,
            "currentSite": self.browser.detect_site(),
        }

    def _merge_persisted_books(
        self,
        discovered: list[dict[str, Any]],
        *,
        update_timestamp_if_empty: bool = True,
    ) -> None:
        prev_ts, prev_books = self._read_store()
        if not discovered and not update_timestamp_if_empty:
            return
        by_id: dict[str, dict[str, Any]] = {str(b["id"]): dict(b) for b in prev_books}
        for item in discovered:
            book_id = str(item["id"])
            existing = by_id.get(book_id, {})
            by_id[book_id] = {
                "id": book_id,
                "site": item.get("site") or existing.get("site") or "web",
                "title": item.get("title") or existing.get("title") or "",
                "author": item.get("author") or existing.get("author") or "",
                "coverUrl": item.get("coverUrl") or existing.get("coverUrl") or None,
                "openUrl": item.get("openUrl") or existing.get("openUrl") or None,
            }
        self._write_store(utc_now_iso(), list(by_id.values()))

    async def sync_catalog(self) -> dict[str, Any]:
        async with self._sync_lock:
            if not await self.browser.ensure_ready():
                raise HTTPException(status_code=503, detail="Chromium browser is not ready")
            _, discovered = await self.browser.scrape_catalog_items()
            self._merge_persisted_books(discovered, update_timestamp_if_empty=True)
            return self.get_catalog()

    async def maybe_opportunistic_sync(self) -> None:
        """Opportunistically refresh catalog.json when visiting authenticated read.amazon.com library."""
        if not self.browser.ready or self.capture.mode == "capturing":
            return
        url = (self.browser.cached_url() or "").strip()
        if not url:
            return
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if "read.amazon.com" not in host:
            return
        if "/ap/signin" in path or "/signin" in path:
            return
        now = time.monotonic()
        if (now - self._last_opportunistic_ts) < 30.0:
            return
        if self._sync_lock.locked():
            return
        self._last_opportunistic_ts = now
        try:
            async with self._sync_lock:
                _, discovered = await self.browser.scrape_catalog_items()
                if discovered:
                    self._merge_persisted_books(discovered, update_timestamp_if_empty=False)
        except Exception as exc:
            logger.debug("Opportunistic catalog sync skipped: %s", exc)

    async def prepare_book(self, book_id: str, req: "CatalogPrepareRequest") -> dict[str, Any]:
        if not BOOK_ID_RE.fullmatch(book_id):
            raise HTTPException(status_code=400, detail="Invalid book_id")

        recipient_sha256: Optional[str] = None
        want_encrypted = False
        if req.recipientPubKey is not None and req.recipientPubKey.strip():
            try:
                pub_bytes = bce.parse_recipient_pubkey_hex(req.recipientPubKey)
            except bce.BceError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            want_encrypted = True
            recipient_sha256 = hashlib.sha256(pub_bytes).hexdigest()

        catalog = self.get_catalog()
        target_book = next((b for b in catalog["books"] if b["id"] == book_id), None)
        if target_book is None:
            raise HTTPException(status_code=404, detail=f"Catalog book not found: {book_id}")

        target_width = int(req.width if req.width is not None else self.browser.display["width"])
        target_height = int(req.height if req.height is not None else self.browser.display["height"])
        target_scale = float(self.browser.display.get("fontScale", DEFAULT_FONT_SCALE))

        # Return an already-complete (or actively capturing) matching job immediately.
        for m in self.capture.list_manifests():
            same_book = (
                m.get("catalogBookId") == book_id
                or (target_book.get("jobId") and m.get("jobId") == target_book["jobId"])
            )
            if not same_book:
                continue
            if not bool(m.get("cleanReader", False)) or int(m.get("cleanReaderVersion", 0)) < 2:
                continue
            if bool(m.get("encrypted", False)) != want_encrypted:
                continue
            if int(m.get("width", 0)) != target_width or int(m.get("height", 0)) != target_height:
                continue
            if abs(float(m.get("fontScale", 1.0)) - target_scale) >= 0.02:
                continue
            if want_encrypted and recipient_sha256:
                m_sha = (m.get("bce") or {}).get("recipientPubKeySha256")
                if m_sha and m_sha != recipient_sha256:
                    continue
            if m.get("complete") or m.get("status") == "capturing":
                return self.capture.summarize_manifest(m)

        if not await self.browser.ensure_ready():
            raise HTTPException(status_code=503, detail="Chromium browser is not ready")

        if req.width is not None or req.height is not None:
            await self.browser.set_display_profile(
                target_width,
                target_height,
                int(self.browser.display["dpi"]),
            )

        open_url = target_book.get("openUrl")
        if open_url:
            await self.browser.navigate(str(open_url))
            if CATALOG_PREPARE_SETTLE_S > 0:
                await asyncio.sleep(CATALOG_PREPARE_SETTLE_S)
            await self.browser.apply_clean_reader_mode(dismiss_chrome=True)

        turn_method = self.browser.get_site_turn_method(target_book.get("site"))
        return await self.capture.start_capture(
            title=str(target_book.get("title") or book_id),
            pace_ms=req.paceMs,
            max_pages=req.maxPages,
            turn_method=turn_method,
            author=str(target_book.get("author") or ""),
            render_mode=req.renderMode,
            recipient_pub_key_hex=req.recipientPubKey,
            catalog_book_id=book_id,
            site=str(target_book.get("site") or ""),
            open_url=str(open_url) if open_url else None,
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


class CatalogPrepareRequest(BaseModel):
    recipientPubKey: Optional[str] = None
    paceMs: int = Field(default=1500, ge=400, le=60000)
    maxPages: int = Field(default=0, ge=0, le=10000)
    renderMode: RenderMode = "text"
    width: Optional[int] = Field(default=None, ge=240, le=2560)
    height: Optional[int] = Field(default=None, ge=240, le=2560)


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

browser_manager = BrowserManager(PROFILE_DIR)
capture_manager = CaptureManager(browser_manager, CACHE_DIR)
catalog_manager = CatalogManager(browser_manager, capture_manager, CACHE_DIR)
_startup_task: Optional[asyncio.Task[None]] = None


async def _browser_startup_loop() -> None:
    while True:
        try:
            if not browser_manager.ready:
                await browser_manager.ensure_ready()
            else:
                await catalog_manager.maybe_opportunistic_sync()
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
    if ready:
        await catalog_manager.maybe_opportunistic_sync()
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


@app.get("/api/catalog", dependencies=[Depends(require_auth)])
async def api_catalog() -> dict[str, Any]:
    return catalog_manager.get_catalog()


@app.post("/api/catalog/sync", dependencies=[Depends(require_auth)])
async def api_catalog_sync() -> dict[str, Any]:
    try:
        return await catalog_manager.sync_catalog()
    except BrowserError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/api/catalog/{book_id}/prepare", dependencies=[Depends(require_auth)])
async def api_catalog_prepare(
    book_id: str,
    req: Optional[CatalogPrepareRequest] = None,
) -> dict[str, Any]:
    try:
        return await catalog_manager.prepare_book(book_id, req or CatalogPrepareRequest())
    except BrowserError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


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
    if req.type in ("launch", "navigate", "reload", "back", "forward", "tap"):
        await catalog_manager.maybe_opportunistic_sync()
    result: dict[str, Any] = {
        "ok": True,
        "type": req.type,
        "currentUrl": browser_manager.cached_url(),
        "pageTitle": browser_manager.page_title,
    }
    if req.type == "tap":
        result["inputFocus"] = await browser_manager.get_focused_input_info()
    return result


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
    ws_send_lock = asyncio.Lock()

    async def send_bytes_locked(data: bytes) -> None:
        async with ws_send_lock:
            await websocket.send_bytes(data)

    async def send_json_locked(data: dict[str, Any]) -> None:
        async with ws_send_lock:
            await websocket.send_json(data)

    try:
        initial_focus = await browser_manager.get_focused_input_info()
        if initial_focus.get("focused"):
            await send_json_locked(initial_focus)
    except WebSocketDisconnect:
        await capture_manager.leave_interactive()
        return
    except Exception as exc:
        logger.debug("Initial input_focus check skipped: %s", exc)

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
                await send_bytes_locked(payload)
            except BrowserError as exc:
                await send_json_locked({"type": "error", "detail": str(exc)})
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
                if msg.get("type") in (
                    "tap",
                    "key",
                    "navigate",
                    "launch",
                    "back",
                    "forward",
                    "reload",
                ):
                    focus_info = await browser_manager.get_focused_input_info()
                    await send_json_locked(focus_info)
            except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                await send_json_locked({"type": "error", "detail": str(exc)})
            except BrowserError as exc:
                await send_json_locked({"type": "error", "detail": str(exc)})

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
