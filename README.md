# CarrelCast

Self-hosted remote Android display + ADB bridge with **BCE1 end-to-end device encryption**, **auto-unlock keyguard**, and **sharp white-clipped 1-bit e-ink rendering** for the Xteink X4 Pro and Bluecarrel ecosystem.

## Architecture

- **`redroid-x4pro`**: Clean upstream `redroid/redroid:12.0.0_64only-latest` running at `480x800` @ `219 DPI` (`androidboot.use_memfd=1`, `androidboot.redroid_gpu_mode=guest`), capped at `2g` RAM, persistent Android `/data` at `/mnt/user/appdata/carrelcast/redroid-x4pro-data`.
- **`carrelcast-bridge`**: Python 3.12 FastAPI + uvicorn + Pillow + `cryptography` + `adb` service exposed on port `8780`, caching capture jobs under `/mnt/user/appdata/carrelcast/cache`.
- **Clean upstream Redroid**: Uses standard upstream Redroid and ADB display/input commands only — no `FLAG_SECURE` bypass exploits or DRM-stripping patches.

## Key Capabilities

- **BCE1 End-to-End Device Encryption (`bridge/bce.py`)**:
  - NIST P-256 ECDH + `SHA256("BCE1|WRAP|" || sharedX || ephemeralPub || recipientPub)` key wrapping + AES-256-GCM.
  - When `POST /api/capture/start` receives `recipientPubKey` (130-hex uncompressed P-256 key), a random `bookKey`, `ephemeralPriv/Pub`, and `bookNoncePrefix` are generated strictly in RAM. Every captured 1-bit page is encrypted **in RAM** before writing `pages/page_XXXXXX.bcechunk` ciphertext+tag to disk — zero plaintext PNGs or bitmaps ever touch disk.
  - `GET /api/capture/{jobId}/book.bce` assembles and streams a complete `.bce` v1 container directly from encrypted chunks (works even after container restarts, with no `bookKey` on disk).
  - `POST /api/bce/encrypt-epub` encrypts uploaded EPUBs into universal `.bce` v1 containers (`payloadType=2`).
- **Auto-Unlock Keyguard**: On ADB connect/startup, automatically applies `locksettings set-disabled true`, `wm dismiss-keyguard`, `svc power stayon true`, and `settings put system screen_off_timeout 2147483647`.
- **Sharp 1-Bit E-Ink Conversion (`renderMode=text|dither`)**:
  - Applies white-level clipping (`luminance >= 215 -> 255`) and dark boost (`luminance <= 90 -> 0`) so off-white and sepia paper renders pure white with zero background speckles.
  - Default `text` mode uses a clean threshold for razor-sharp typography; `dither` mode applies Floyd-Steinberg dithering to midtone illustrations while keeping white-clipped backgrounds clean.
- **Dynamic App Discovery**: Reports core reading/store apps (`com.amazon.kindle`, `com.kobobooks.android`, `com.overdrive.mobile.android.libby`, `com.aurora.store`) plus any additional user-installed third-party Android apps dynamically.

## Deployment (Unraid / Docker Compose)

1. Prepare host directories and optional `.env`:
   ```bash
   mkdir -p /mnt/user/appdata/carrelcast/{redroid-x4pro-data,cache}
   cp .env.example /mnt/user/appdata/carrelcast/.env
   ```
2. Build and start the stack:
   ```bash
   docker compose -p carrelcast -f docker-compose.yml up -d --build
   ```
3. Expose cleanly over Tailscale HTTPS:
   ```bash
   tailscale serve --bg --https=8780 http://127.0.0.1:8780
   ```

### Unraid Kernel Note (`psi=1`)

Unraid `7.4.1` compiles `binderfs` and `CONFIG_PSI=y` into the kernel, so Redroid starts without out-of-tree kernel modules. Appending `psi=1` to `/boot/syslinux/syslinux.cfg` on a future reboot enables PSI so Android's `lmkd` connects immediately and speeds up app launches.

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
| `GET /health` | Liveness, `adbConnected`, `keyguardUnlocked`, `mode`, `display`, `activeCapture` |
| `GET /api/status` | Full status including `keyguardUnlocked`, dynamic `apps`, `display`, `activeCapture`, `jobs` |
| `WS /api/stream` | Live interactive stream (`format`, `quality`, `fps`, `preview1bit`, `renderMode`, `token`); pauses active capture |
| `GET /api/frame.png` | Single PNG snapshot (`?preview1bit=0\|1&renderMode=text\|dither`) |
| `POST /api/input` | Send `tap`, `swipe`, `key`, `text`, or `launch` |
| `POST /api/display/text-size` | Adjust `fontScale` (`0.7..2.0`), `dpi` (`120..480`), or `action` (`larger`/`smaller`/`reset`) |
| `POST /api/display/profile` | Apply `width`, `height`, and `dpi` via `wm size` & `wm density` |
| `POST /api/capture/start` | Start 1-bit capture (`title`, `author`, `paceMs`, `maxPages`, `turnMethod`, `renderMode`, optional `recipientPubKey`) |
| `POST /api/capture/stop` | Stop active capture job and wipe in-RAM encryption key |
| `POST /api/capture/{jobId}/pause` | Pause active capture job |
| `POST /api/capture/{jobId}/resume` | Resume paused capture job |
| `GET /api/capture/jobs` | List cached capture jobs (with `encrypted` and `bceReady` flags) |
| `GET /api/capture/{jobId}/manifest` | Full job manifest |
| `GET /api/capture/{jobId}/book.bce` | Assemble and stream encrypted `.bce` v1 pagebook container (`application/octet-stream`) |
| `GET /api/capture/{jobId}/pages/{index}` | Fetch legacy unencrypted page (`?format=1bit_zlib\|1bit_raw\|png`) |
| `DELETE /api/capture/{jobId}` | Delete a cached capture job |
| `POST /api/bce/encrypt-epub` | Multipart upload (`file`, `recipientPubKey`, `title`, `author`) returning encrypted `.bce` v1 EPUB container |
