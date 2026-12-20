# CarrelCast

Self-hosted persistent **Playwright/Chromium** e-reader bridge with **BCE1 end-to-end device encryption**, **supported reader sites menu**, and **sharp white-clipped 1-bit e-ink rendering** for the Xteink X4 Pro and Bluecarrel ecosystem.

## Architecture

- **Single non-privileged container (`carrelcast`)**: Built on `mcr.microsoft.com/playwright/python:v1.52.0-noble` with FastAPI, uvicorn, Pillow, `cryptography`, and headless Chromium (`shm_size: 1g`, `mem_limit: 1g`, **no `--privileged`**).
- **Persistent browser profile**: Mounts `/mnt/user/appdata/carrelcast/chromium-profile:/data/profile` as Chromium's `user-data-dir` so Kindle Cloud Reader, Libby, and other reader logins, cookies, localStorage, and IndexedDB survive container restarts.
- **Desktop Cloud Reader viewport**: Runs headless Chromium at `480x800` (`device_scale_factor=1`, instant live resize via `POST /api/display/profile`) with a modern Desktop Linux Chrome User-Agent so `read.amazon.com` and `libbyapp.com` serve their full desktop web readers directly without mobile-app redirects or Android `FLAG_SECURE` black screens.

## Key Capabilities

- **BCE1 End-to-End Device Encryption (`bridge/bce.py`)**:
  - NIST P-256 ECDH + `SHA256("BCE1|WRAP|" || sharedX || ephemeralPub || recipientPub)` key wrapping + AES-256-GCM.
  - When `POST /api/capture/start` receives `recipientPubKey` (130-hex uncompressed P-256 key), a random `bookKey`, `ephemeralPriv/Pub`, and `bookNoncePrefix` are generated strictly in RAM. Every captured 1-bit page is encrypted **in RAM** before writing `pages/page_XXXXXX.bcechunk` ciphertext+tag to disk — zero plaintext PNGs or bitmaps ever touch disk.
  - `GET /api/capture/{jobId}/book.bce` assembles and streams a complete `.bce` v1 container directly from encrypted chunks (works even after container restarts, with no `bookKey` on disk).
  - `POST /api/bce/encrypt-epub` encrypts uploaded EPUBs into universal `.bce` v1 containers (`payloadType=2`).
- **Supported Reader Sites Menu & Browser Navigation**:
  - Default presets (override with `SITES_JSON`):
    - `kindle` — Kindle Cloud Reader (`https://read.amazon.com`)
    - `libby` — Libby (`https://libbyapp.com`)
    - `gutenberg` — Project Gutenberg (`https://www.gutenberg.org`)
    - `archive` — Internet Archive (`https://archive.org/details/texts`)
  - Supports `launch` (by site `id`, legacy Android package alias, or `http(s)://` URL), `navigate`, `back`, `forward`, `reload`, `tap`, smooth scroll / page-turn `swipe`, `key` (Android keycodes and Playwright key names), and `text`.
- **Sharp 1-Bit E-Ink Conversion (`renderMode=text|dither`)**:
  - Applies white-level clipping (`luminance >= 215 -> 255`) and dark boost (`luminance <= 90 -> 0`) so off-white and sepia paper renders pure white with zero background speckles.
  - Default `text` mode uses a clean threshold for razor-sharp typography; `dither` mode applies Floyd-Steinberg dithering to midtone illustrations while keeping white-clipped backgrounds clean.

## Deployment (Unraid / Docker Compose)

1. Prepare host directories and optional `.env`:
   ```bash
   mkdir -p /mnt/user/appdata/carrelcast/{chromium-profile,cache}
   cp .env.example /mnt/user/appdata/carrelcast/.env
   ```
2. Build and start the container:
   ```bash
   docker compose -p carrelcast -f docker-compose.yml up -d --build
   ```
3. Expose over HTTPS (choose one or both):
   * **Tailscale Serve (private tailnet only):**
     ```bash
     tailscale serve --bg --https=8780 http://127.0.0.1:8780
     ```
   * **Cloudflare Tunnel (public HTTPS — Bearer token required):**
     1. Set a strong random `REMOTE_READER_TOKEN` (`openssl rand -hex 32`) in `/mnt/user/appdata/carrelcast/.env` before exposing the service.
     2. Set `BRIDGE_BIND_HOST=<host-lan-ip>` (so `cloudflared` on Docker bridge can reach port `8780` without colliding with Tailscale Serve on your tailnet IP) and recreate the container with `--env-file /mnt/user/appdata/carrelcast/.env`.
     3. Route `https://carrelcast.example.com` → `http://<host-lan-ip>:8780` in your Cloudflare Tunnel and configure that HTTPS URL + Bearer token in Bluecarrel.

## Running Tests Locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r bridge/requirements.txt pytest httpx
.venv/bin/pytest -v
```

## API Reference (Port `8780`)

All `/api/*` endpoints accept `Authorization: Bearer <REMOTE_READER_TOKEN>` when `REMOTE_READER_TOKEN` (or `CARRELCAST_TOKEN`) is non-empty (`/api/stream` also accepts `?token=...`).

| Method & Path | Description |
|---|---|
| `GET /health` | Liveness, `backend: "chromium"`, `browserReady`, `adbConnected` (compat alias), `mode`, `display`, `currentUrl`, `pageTitle`, `activeCapture` |
| `GET /api/status` | Full status including `sites`, backward-compatible `apps`, `currentUrl`, `pageTitle`, `display`, `activeCapture`, `jobs` |
| `GET /api/catalog` | Merged catalog of discovered reader books + cached capture jobs (`books`, `lastSyncedAt`, `currentSite`) |
| `POST /api/catalog/sync` | Scrape currently open Kindle Cloud Reader or Libby shelf DOM into persisted `catalog.json` |
| `POST /api/catalog/{bookId}/prepare` | Return matching complete job or resize, open `openUrl`, and start capture linked to `catalogBookId` |
| `WS /api/stream` | Live interactive stream (`format`, `quality`, `fps`, `preview1bit`, `renderMode`, `token`); pauses active capture |
| `GET /api/frame.png` | Single PNG snapshot (`?preview1bit=0\|1&renderMode=text\|dither`) |
| `POST /api/input` | Send `tap`, `swipe`, `key`, `text`, `launch`, `navigate`, `reload`, `back`, or `forward` |
| `POST /api/display/text-size` | Adjust `fontScale` (`0.7..2.0`), `dpi` (`120..480`), or `action` (`larger`/`smaller`/`reset`) via persisted Chromium CSS zoom |
| `POST /api/display/profile` | Instantly resize Chromium viewport (`width`, `height`, `dpi`) |
| `POST /api/capture/start` | Start 1-bit capture (`title`, `author`, `paceMs`, `maxPages`, `turnMethod: arrow_right\|volume_down\|tap_right`, `renderMode`, optional `recipientPubKey`) |
| `POST /api/capture/stop` | Stop active capture job and wipe in-RAM encryption key |
| `POST /api/capture/{jobId}/pause` | Pause active capture job |
| `POST /api/capture/{jobId}/resume` | Resume paused capture job |
| `GET /api/capture/jobs` | List cached capture jobs (with `encrypted` and `bceReady` flags) |
| `GET /api/capture/{jobId}/manifest` | Full job manifest |
| `GET /api/capture/{jobId}/book.bce` | Assemble and stream encrypted `.bce` v1 pagebook container (`application/octet-stream`) |
| `GET /api/capture/{jobId}/pages/{index}` | Fetch legacy unencrypted page (`?format=1bit_zlib\|1bit_raw\|png`) |
| `DELETE /api/capture/{jobId}` | Delete a cached capture job |
| `POST /api/bce/encrypt-epub` | Multipart upload (`file`, `recipientPubKey`, `title`, `author`) returning encrypted `.bce` v1 EPUB container |
